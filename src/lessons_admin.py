"""
Lessons from the bot (admin only): start / end a lesson, list active ones.

Same table and the same rules as the site (tutor_api app/lessons/store.py):
homework_control.lesson_sessions, times in naive UTC, one active lesson per student,
end = ended_at now + status 'completed'. The site shows these lessons as usual;
a wrong end time can be fixed there ("Fix time").
"""
import configparser
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from connectors.mysql import SQLConnector

CREDS_PATH = os.getenv("CREDS_PATH") or os.path.join(os.path.dirname(__file__), "../creds.ini")
TABLE = "homework_control.lesson_sessions"

try:
    from zoneinfo import ZoneInfo
    MSK = ZoneInfo("Europe/Moscow")
except Exception:                      # no tz database on the server
    MSK = timezone(timedelta(hours=3))


def _connect() -> SQLConnector:
    config = configparser.ConfigParser()
    config.read(CREDS_PATH)
    main = config["MAIN"]
    return SQLConnector(main["dbname"], main["username"], main["password"], main["rds_endpoint"])


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def msk(dt: datetime) -> str:
    """Naive UTC → 'HH:MM' Moscow time."""
    return dt.replace(tzinfo=timezone.utc).astimezone(MSK).strftime("%H:%M")


def _rows(sql: SQLConnector) -> List[Dict]:
    return [{"id": int(r[0]), "student": str(r[1]), "started_at": r[2]} for r in sql.cursor.fetchall()]


def active_sessions() -> List[Dict]:
    with _connect() as sql:
        sql.cursor.execute(f"SELECT id, student_username, started_at FROM {TABLE} "
                           f"WHERE status = 'active' ORDER BY started_at")
        return _rows(sql)


def active_for(student: str) -> Optional[Dict]:
    with _connect() as sql:
        sql.cursor.execute(f"SELECT id, student_username, started_at FROM {TABLE} "
                           f"WHERE student_username = %s AND status = 'active' LIMIT 1", (student,))
        rows = _rows(sql)
    return rows[0] if rows else None


def start(student: str, teacher: str = "admin") -> Dict:
    """New active lesson; if the student already has one — that one is returned (created=False)."""
    existing = active_for(student)
    if existing:
        return {**existing, "created": False}
    now = utcnow()
    with _connect() as sql:
        sql.cursor.execute(f"INSERT INTO {TABLE} (teacher_username, student_username, started_at, status) "
                           f"VALUES (%s, %s, %s, 'active')", (teacher, student, now))
        sql.connection.commit()
        new_id = sql.cursor.lastrowid
    return {"id": int(new_id), "student": student, "started_at": now, "created": True}


def end(session_id: int) -> Optional[Dict]:
    """End an active lesson now. None — it is not active any more (ended on the site, etc.)."""
    now = utcnow()
    with _connect() as sql:
        sql.cursor.execute(f"SELECT id, student_username, started_at FROM {TABLE} "
                           f"WHERE id = %s AND status = 'active'", (int(session_id),))
        rows = _rows(sql)
        if not rows:
            return None
        sql.cursor.execute(f"UPDATE {TABLE} SET ended_at = %s, status = 'completed' "
                           f"WHERE id = %s AND status = 'active'", (now, int(session_id)))
        sql.connection.commit()
    return {**rows[0], "ended_at": now}


def is_student(name: str) -> bool:
    """Users.role = 'student' (as the site's lesson page); if the bot cannot read Users — True."""
    try:
        with _connect() as sql:
            sql.cursor.execute("SELECT 1 FROM tasks_done.Users WHERE username = %s AND role = 'student' LIMIT 1",
                               (name,))
            return sql.cursor.fetchone() is not None
    except Exception:
        return True
