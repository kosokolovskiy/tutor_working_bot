"""
Who is who for the bot: student username <-> Telegram chat_id, admin chat_id, and
whether the admin has blocked the bot for a student.

Primary source — tables on the site's side (homework_control.telegram_links /
telegram_link_codes, created and managed by the site's Administration page).
Fallback — creds.ini ([USERS] name = chat_id, [ID_USERS] chat_id = name): a student
who is not in the table (or has no chat_id there) keeps working as before. If the
database is unavailable, the bot works from creds.ini only.

Blocking is stored by username, so it also applies to students who are only in
creds.ini.
"""
import configparser
import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Dict, Optional, Set

from connectors.mysql import SQLConnector

CREDS_PATH = os.getenv("CREDS_PATH") or os.path.join(os.path.dirname(__file__), "../creds.ini")
DB = "homework_control"
CACHE_TTL = 60  # seconds; the periodic loop refreshes it anyway

BLOCKED_TEXT = "Вам недоступен сервис телеграм бота"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


class DbDirectory:
    def __init__(self, creds_path: str = CREDS_PATH):
        self._creds_path = creds_path
        self._lock = threading.Lock()
        self._loaded_at = 0.0
        self._table_chats: Dict[str, int] = {}   # username -> chat_id (from the table)
        self._blocked: Set[str] = set()          # usernames blocked by the admin

    # ── sources ──────────────────────────────────────────────────────

    def _config(self) -> configparser.ConfigParser:
        config = configparser.ConfigParser()
        config.read(self._creds_path)
        return config

    def _ini_users(self) -> Dict[str, int]:
        config = self._config()
        if not config.has_section("USERS"):
            return {}
        out = {}
        for name, value in config["USERS"].items():
            try:
                out[name.lower()] = int(value)
            except ValueError:
                continue
        return out

    def _connect(self) -> SQLConnector:
        main = self._config()["MAIN"]
        return SQLConnector(main["dbname"], main["username"], main["password"], main["rds_endpoint"])

    def refresh(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._loaded_at < CACHE_TTL:
            return
        try:
            with self._connect() as sql:
                sql.cursor.execute(
                    f"SELECT username, chat_id, is_blocked FROM {DB}.telegram_links"
                )
                rows = sql.cursor.fetchall()
        except Exception as e:
            # Table not created yet / DB down — keep the last known state, creds.ini still works
            logging.warning(f"telegram_links unavailable, using creds.ini only: {e}")
            self._loaded_at = time.monotonic()
            return
        chats, blocked = {}, set()
        for username, chat_id, is_blocked in rows:
            name = str(username).lower()
            if chat_id:
                chats[name] = int(chat_id)
            if is_blocked:
                blocked.add(name)
        with self._lock:
            self._table_chats, self._blocked = chats, blocked
            self._loaded_at = time.monotonic()

    # ── lookups ──────────────────────────────────────────────────────

    def all_chats(self) -> Dict[str, int]:
        """username -> chat_id: table first, creds.ini for everyone else (blocked included)."""
        self.refresh()
        merged = self._ini_users()
        with self._lock:
            # a chat linked on the site wins over an old creds.ini entry for the same chat
            linked_chats = set(self._table_chats.values())
            merged = {n: c for n, c in merged.items() if c not in linked_chats or n in self._table_chats}
            merged.update(self._table_chats)
        return merged

    def users(self) -> Dict[str, int]:
        """Students who may use the bot (not blocked) -> chat_id. Admin is excluded."""
        with self._lock:
            blocked = set(self._blocked)
        return {n: c for n, c in self.all_chats().items() if n not in blocked and n != "admin"}

    def admin_id(self) -> int:
        chat = self.all_chats().get("admin")
        if chat is None:
            raise KeyError("admin chat_id is not configured")
        return chat

    def name_by_chat(self, chat_id: int) -> Optional[str]:
        for name, chat in self.all_chats().items():
            if chat == int(chat_id):
                return name
        config = self._config()
        if config.has_section("ID_USERS"):
            return config["ID_USERS"].get(str(chat_id))
        return None

    def chat_by_name(self, name: str) -> Optional[int]:
        return self.all_chats().get(name.strip().lower())

    def is_blocked_name(self, name: str) -> bool:
        self.refresh()
        with self._lock:
            return name.strip().lower() in self._blocked

    def is_blocked_chat(self, chat_id: int) -> bool:
        name = self.name_by_chat(chat_id)
        return bool(name) and name != "admin" and self.is_blocked_name(name)

    # ── writes ───────────────────────────────────────────────────────

    def link(self, code: str, chat_id: int) -> Optional[str]:
        """Consume a one-time code from the site's link. Returns the username or None
        if the code is unknown, used or expired."""
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        now = _utcnow()
        with self._connect() as sql:
            sql.cursor.execute(
                f"SELECT username FROM {DB}.telegram_link_codes "
                "WHERE code_hash = %s AND used_at IS NULL AND expires_at > %s",
                (code_hash, now),
            )
            row = sql.cursor.fetchone()
            if not row:
                return None
            username = str(row[0]).lower()
            # one chat belongs to one student: drop it from anyone else first
            sql.cursor.execute(
                f"UPDATE {DB}.telegram_links SET chat_id = NULL, linked_at = NULL, updated_at = %s "
                "WHERE chat_id = %s AND username <> %s",
                (now, chat_id, username),
            )
            sql.cursor.execute(
                f"INSERT INTO {DB}.telegram_links (username, chat_id, linked_at, bot_blocked_by_user, updated_at) "
                "VALUES (%s, %s, %s, 0, %s) "
                "ON DUPLICATE KEY UPDATE chat_id = VALUES(chat_id), linked_at = VALUES(linked_at), "
                "bot_blocked_by_user = 0, updated_at = VALUES(updated_at)",
                (username, chat_id, now, now),
            )
            sql.cursor.execute(
                f"UPDATE {DB}.telegram_link_codes SET used_at = %s, used_chat_id = %s WHERE code_hash = %s",
                (now, chat_id, code_hash),
            )
            sql.connection.commit()
        self.refresh(force=True)
        return username

    def mark_bot_blocked_by_user(self, chat_id: int) -> None:
        """Telegram answered 403: the student blocked the bot."""
        try:
            with self._connect() as sql:
                sql.cursor.execute(
                    f"UPDATE {DB}.telegram_links SET bot_blocked_by_user = 1, updated_at = %s WHERE chat_id = %s",
                    (_utcnow(), chat_id),
                )
                sql.connection.commit()
        except Exception as e:
            logging.warning(f"cannot mark chat {chat_id} as blocked-by-user: {e}")


directory = DbDirectory()
