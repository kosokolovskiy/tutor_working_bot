"""
Homework tasks inside the bot: /todo shows the student's open homework tasks as buttons,
a button opens the task statement, the next text message is checked against the answer.

Nothing is written anywhere: the check only tells the student whether the answer is right.
The task stays unsolved on the site — the student submits it there as usual.

Statements come from inf_tasks.t_<N> (HTML from sdamgia), answers from inf_answers.t_<N>
(the same tables the site uses). HTML is converted to the small subset Telegram supports;
pictures and attached files are downloaded by the bot (only from sdamgia hosts) and sent
as photos / documents.
"""
import configparser
import html
import logging
import os
import re
from html.parser import HTMLParser
from typing import List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests
from connectors.mysql import SQLConnector

CREDS_PATH = os.getenv("CREDS_PATH") or os.path.join(os.path.dirname(__file__), "../creds.ini")
BASE_URL = "https://ege.sdamgia.ru/"
ALLOWED_HOST_SUFFIX = "sdamgia.ru"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
TG_TEXT_LIMIT = 4000

_FILE_EXT = re.compile(r"\.(zip|rar|7z|txt|csv|xlsx?|ods|docx?|pdf|py|dat)$", re.I)
_FILE_PATH = re.compile(r"/(get_file|download)\b", re.I)

_SUP = str.maketrans("0123456789+-=()n", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ")
_SUB = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")


# ─── Database ────────────────────────────────────────────────────────

def _connect() -> SQLConnector:
    config = configparser.ConfigParser()
    config.read(CREDS_PATH)
    main = config["MAIN"]
    return SQLConnector(main["dbname"], main["username"], main["password"], main["rds_endpoint"])


def _fetch(db: str, task_num: int, num: int) -> Optional[str]:
    if not 1 <= int(task_num) <= 27:
        return None
    with _connect() as sql:
        # task_num is checked to be 1..27 (a table name cannot be a query parameter)
        sql.cursor.execute(f"SELECT task FROM {db}.t_{int(task_num)} WHERE num = %s", (int(num),))
        row = sql.cursor.fetchone()
    return row[0] if row else None


def open_tasks(student: str, days_back: int = 350) -> List[Tuple[int, int]]:
    """Homework tasks not solved yet: [(task_num, num)], sorted.
    Same rule as /check (assigned in the last `days_back` days minus correct answers in the logs),
    but the columns `1`..`27` are read by name, not by position."""
    import json
    from datetime import datetime, timedelta
    from db_info.difference import DBAnalyzer

    start = (datetime.now() - timedelta(days=days_back)).date().strftime("%Y-%m-%d")
    cols = ", ".join(f"`{i}`" for i in range(1, 28))
    with _connect() as sql:
        sql.cursor.execute(f"SELECT {cols} FROM assigned WHERE date > %s AND name = %s", (start, student))
        rows = sql.cursor.fetchall()
    assigned = set()
    for row in rows:
        for task_num, raw in enumerate(row, 1):
            try:
                assigned.update((task_num, int(n)) for n in json.loads(raw or "[]"))
            except (TypeError, ValueError):
                continue
    if not assigned:
        return []
    df = DBAnalyzer()._get_mongo_df(student)
    done = set()
    if df is not None and len(df):
        df = df[(df["D"] > start) & (df["USER"] == student)]
        for _, r in df.iterrows():
            try:
                done.add((int(r["task"]), int(r["num"])))
            except (TypeError, ValueError):
                continue
    return sorted(assigned - done)


def active_lesson_id(student: str) -> Optional[int]:
    """Id of the student's active lesson (homework_control.lesson_sessions, as on the site)."""
    with _connect() as sql:
        sql.cursor.execute(
            "SELECT id FROM homework_control.lesson_sessions "
            "WHERE student_username = %s AND status = 'active' LIMIT 1", (student,))
        row = sql.cursor.fetchone()
    return int(row[0]) if row else None


def statement_html(task_num: int, num: int) -> Optional[str]:
    return _fetch("inf_tasks", task_num, num)


def is_correct(task_num: int, num: int, answer: str) -> Optional[bool]:
    """None — no answer for this task in the database. Same rule as on the site:
    exact match, or the same values separated by any whitespace."""
    correct = _fetch("inf_answers", task_num, num)
    if correct is None:
        return None
    correct, answer = str(correct).strip(), (answer or "").strip()
    return answer == correct or (bool(answer.split()) and answer.split() == correct.split())


# ─── HTML → Telegram ─────────────────────────────────────────────────

class _Converter(HTMLParser):
    """Statement HTML → Telegram HTML text + pictures + attached files."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: List[str] = []
        self.images: List[str] = []
        self.files: List[Tuple[str, str]] = []
        self._script = 0
        self._sup = self._sub = 0
        self._table: Optional[List[List[str]]] = None
        self._cell: Optional[List[str]] = None
        self._link: Optional[Tuple[str, List[str]]] = None

    # text goes to the current table cell, link or the main output
    def _emit(self, text: str, raw: bool = False) -> None:
        if self._cell is not None:
            self._cell.append(text)
        elif self._link is not None:
            self._link[1].append(text)
        else:
            self.out.append(text if raw else html.escape(text))

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self._script += 1
        elif tag in ("p", "div", "br", "li"):
            self._emit("\n")
        elif tag in ("b", "strong") and self._cell is None and self._link is None:
            self._emit("<b>", raw=True)
        elif tag in ("i", "em") and self._cell is None and self._link is None:
            self._emit("<i>", raw=True)
        elif tag == "sup":
            self._sup += 1
        elif tag == "sub":
            self._sub += 1
        elif tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._table.append([])
        elif tag in ("td", "th") and self._table is not None:
            self._cell = []
        elif tag == "img":
            src = a.get("src") or ""
            alt = (a.get("alt") or "").strip()
            if "/formula/" in src or "tex" in (a.get("class") or ""):
                self._emit(alt or "[formula]")       # sdamgia formulas: picture with TeX in alt
            elif src:
                self.images.append(urljoin(BASE_URL, src))
                self._emit(f"[picture {len(self.images)}]")
        elif tag == "a":
            href = a.get("href") or ""
            if _FILE_EXT.search(href.split("?")[0]) or _FILE_PATH.search(href):
                self._link = (urljoin(BASE_URL, href), [])

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._script = max(0, self._script - 1)
        elif tag in ("b", "strong") and self._cell is None and self._link is None:
            self._emit("</b>", raw=True)
        elif tag in ("i", "em") and self._cell is None and self._link is None:
            self._emit("</i>", raw=True)
        elif tag == "sup":
            self._sup = max(0, self._sup - 1)
        elif tag == "sub":
            self._sub = max(0, self._sub - 1)
        elif tag in ("td", "th") and self._cell is not None and self._table:
            self._table[-1].append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "table" and self._table is not None:
            rows = [r for r in self._table if r]
            self._table = None
            if rows:
                width = max(len(r) for r in rows)
                cols = [max(len(r[i]) if i < len(r) else 0 for r in rows) for i in range(width)]
                lines = [" | ".join((r[i] if i < len(r) else "").ljust(cols[i]) for i in range(width)).rstrip()
                         for r in rows]
                self.out.append("\n<pre>" + html.escape("\n".join(lines)) + "</pre>\n")
        elif tag == "a" and self._link is not None:
            url, parts = self._link
            self._link = None
            name = " ".join("".join(parts).split()) or url.rsplit("/", 1)[-1]
            self.files.append((url, name))
            self._emit(f"[file: {name}]")

    def handle_data(self, data):
        if self._script:
            return
        # line breaks in HTML source are just spaces; real breaks come from <p>/<br>/<div>
        data = re.sub(r"\s+", " ", data)
        if self._sup or self._sub:
            data = data.strip()
            if not data:
                return
            table, allowed, mark = ((_SUP, "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ", "^") if self._sup
                                    else (_SUB, "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎", "_"))
            mapped = data.replace(" ", "").translate(table)
            data = mapped if all(c in allowed for c in mapped) else f"{mark}({data})"
        self._emit(data)


def to_telegram(statement: str) -> Tuple[str, List[str], List[Tuple[str, str]]]:
    """→ (Telegram HTML text, picture URLs, [(file URL, name)])."""
    conv = _Converter()
    conv.feed(statement or "")
    conv.close()
    text = "".join(conv.out).replace("\xa0", " ")
    # tidy spaces outside <pre> (tables keep their column alignment)
    chunks = re.split(r"(<pre>.*?</pre>)", text, flags=re.S)
    for i in range(0, len(chunks), 2):
        c = re.sub(r"[ \t]*\n[ \t]*", "\n", chunks[i])
        chunks[i] = re.sub(r"[ \t]{2,}", " ", c)
    text = "".join(chunks)
    # "Tasks" / "Задание 77." — page heading from sdamgia, the bot shows its own title
    text = re.sub(r"^\s*Tasks\s*\n", "", text)
    text = re.sub(r"^\s*Задание\s+\d+\.?\s*\n", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, conv.images, conv.files


def split_text(text: str, limit: int = TG_TEXT_LIMIT) -> List[str]:
    """Split by paragraphs so that each part fits into one Telegram message."""
    parts, cur = [], ""
    for para in text.split("\n\n"):
        if len(cur) + len(para) + 2 > limit and cur:
            parts.append(cur)
            cur = ""
        while len(para) > limit:          # a huge paragraph — hard cut (rare)
            parts.append(para[:limit])
            para = para[limit:]
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        parts.append(cur)
    return parts


# ─── Downloads (pictures, files) ─────────────────────────────────────

# same domains as the site's download proxy (tutor_api tasks.py /download-proxy)
ALLOWED_DOMAINS = ("sdamgia.ru", "kpolyakov.spb.ru")
MAX_REDIRECTS = 5


def _allowed(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme in ("http", "https") and any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def download(url: str) -> Optional[bytes]:
    """Only the allowed domains (the HTML came from outside) — checked on every redirect hop
    (sdamgia's get_file?id=… redirects to the file). HTML instead of a file (captcha) → None.
    Size limit as in Telegram."""
    try:
        for _ in range(MAX_REDIRECTS + 1):
            if not _allowed(url):
                logging.warning(f"task_viewer: skipped download from {urlsplit(url).hostname}")
                return None
            with requests.get(url, timeout=20, stream=True, allow_redirects=False) as r:
                if r.is_redirect and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                if r.status_code != 200 or "text/html" in r.headers.get("content-type", ""):
                    return None
                data = b""
                for chunk in r.iter_content(64 * 1024):
                    data += chunk
                    if len(data) > MAX_DOWNLOAD_BYTES:
                        return None
                return data
        return None
    except Exception as e:
        logging.warning(f"task_viewer: download failed {url}: {type(e).__name__}")
        return None


def is_svg(data: bytes) -> bool:
    head = data[:512].lstrip().lower()
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:2048].lower())


# ─── Manual homework (written on the site: homework_control.homework_md, kind='manual') ───

def manual_homeworks(student: str, limit: int = 10) -> List[Tuple[str, str]]:
    """Manual homework not marked done on the site: [(YYYY-MM-DD, Markdown)], newest first."""
    with _connect() as sql:
        sql.cursor.execute(
            "SELECT hw_date, content_md FROM homework_control.homework_md "
            "WHERE student_name = %s AND kind = 'manual' AND is_done = 0 "
            "ORDER BY hw_date DESC LIMIT %s", ((student or "").lower(), int(limit)))
        rows = sql.cursor.fetchall()
    return [(str(d)[:10], md or "") for d, md in rows]


def manual_homework(student: str, hw_date: str) -> Optional[str]:
    with _connect() as sql:
        sql.cursor.execute(
            "SELECT content_md FROM homework_control.homework_md "
            "WHERE student_name = %s AND hw_date = %s AND kind = 'manual'",
            ((student or "").lower(), hw_date))
        row = sql.cursor.fetchone()
    return row[0] if row else None


_MD_INLINE = re.compile(
    r"`([^`\n]+)`"                                   # 1 code
    r"|!?\[([^\]\n]*)\]\((https?://[^)\s]+)\)"       # 2,3 link / picture
    r"|\*\*([^*\n]+)\*\*|__([^_\n]+)__"              # 4,5 bold
    r"|\*([^*\n]+)\*|(?<!\w)_([^_\n]+)_(?!\w)")       # 6,7 italic


def _md_inline(text: str) -> str:
    out, pos = [], 0
    for m in _MD_INLINE.finditer(text):
        out.append(html.escape(text[pos:m.start()]))
        code, label, url, b1, b2, i1, i2 = m.groups()
        if code is not None:
            out.append(f"<code>{html.escape(code)}</code>")
        elif url is not None:
            out.append(f'<a href="{html.escape(url)}">{html.escape(label or url)}</a>')
        elif (b1 or b2) is not None:
            out.append(f"<b>{html.escape(b1 or b2)}</b>")
        else:
            out.append(f"<i>{html.escape(i1 or i2)}</i>")
        pos = m.end()
    out.append(html.escape(text[pos:]))
    return "".join(out)


def md_to_telegram(md: str) -> str:
    """Homework Markdown → the HTML subset Telegram supports (headings → bold, lists → •,
    ``` blocks → <pre>, inline code / bold / italic / links). Anything else stays plain text."""
    lines, out, code = (md or "").replace("\r\n", "\n").split("\n"), [], None
    for line in lines:
        if line.strip().startswith("```"):
            if code is None:
                code = []
            else:
                out.append("<pre>" + html.escape("\n".join(code)) + "</pre>")
                code = None
            continue
        if code is not None:
            code.append(line)
            continue
        h = re.match(r"^\s{0,3}#{1,6}\s+(.*)$", line)
        li = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        if h:
            out.append(f"<b>{_md_inline(h.group(1).strip())}</b>")
        elif re.match(r"^\s*([-*_]\s*){3,}$", line):
            out.append("———")
        elif li:
            out.append(f"{li.group(1)}• {_md_inline(li.group(2))}")
        else:
            out.append(_md_inline(line))
    if code is not None:
        out.append("<pre>" + html.escape("\n".join(code)) + "</pre>")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
