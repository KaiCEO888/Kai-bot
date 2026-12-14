"""Общая обвязка Кая: подключение к SQLite, безопасные миграции, часовые пояса.

Ничего из существующих колонок не трогаем: только добавляем новые
(last_seen_ts, tz, ping_streak ...) и новые таблицы reminders / stickers.
"""
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # python < 3.9
    ZoneInfo = None

log = logging.getLogger("kai.db")

DB_PATH = os.getenv("KAI_DB_PATH", "kai_memory.db")
DEFAULT_TZ = "Europe/Moscow"

# Если в контейнере нет tzdata, считаем по фиксированным смещениям (в РФ нет перехода на летнее время).
_FALLBACK_HOURS = {
    "Europe/Kaliningrad": 2, "Europe/Moscow": 3, "Europe/Minsk": 3, "Europe/Samara": 4,
    "Asia/Yekaterinburg": 5, "Asia/Almaty": 5, "Asia/Omsk": 6, "Asia/Novosibirsk": 7,
    "Asia/Krasnoyarsk": 7, "Asia/Irkutsk": 8, "Asia/Yakutsk": 9, "Asia/Vladivostok": 10,
}

USER_COLUMNS = {
    "tz": f"TEXT DEFAULT '{DEFAULT_TZ}'",
    "tz_set": "INTEGER DEFAULT 0",       # пользователь сам подтвердил пояс
    "last_seen_ts": "REAL",              # unix-время последнего сообщения ПОЛЬЗОВАТЕЛЯ
    "rhythm_hours": "REAL",              # типичная пауза между сессиями (в «бодрствующих» часах)
    "sessions": "INTEGER DEFAULT 0",
    "ping_streak": "INTEGER DEFAULT 0",  # сколько проактивных сообщений подряд без ответа
    "last_ping_ts": "REAL",
    "snooze_until": "REAL",
    "blocked": "INTEGER DEFAULT 0",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    due_ts REAL NOT NULL,
    created_ts REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending / sending / sent / failed / cancelled
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(status, due_ts);
CREATE INDEX IF NOT EXISTS idx_reminders_user ON reminders(user_id, status);

CREATE TABLE IF NOT EXISTS stickers(
    file_unique_id TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    emoji TEXT,
    set_name TEXT,
    tag TEXT NOT NULL,
    uses INTEGER NOT NULL DEFAULT 0,
    last_used REAL
);
CREATE INDEX IF NOT EXISTS idx_stickers_tag ON stickers(tag);
"""


@contextmanager
def conn():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def parse_ts(v):
    """Приводит что угодно (unix, строку ISO, 'YYYY-MM-DD HH:MM:SS') к unix-времени UTC."""
    if v is None or v == "":
        return None
    try:
        x = float(v)
        return x / 1000 if x > 1e12 else x
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def get_tz(name: str | None):
    name = name or DEFAULT_TZ
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return timezone(timedelta(hours=_FALLBACK_HOURS.get(name, 3)))


def user_tz_info(user_id: int):
    """(tzinfo, tz_set) для пользователя."""
    with conn() as c:
        r = c.execute("SELECT tz, tz_set FROM users WHERE user_id=?", (user_id,)).fetchone()
    if not r:
        return get_tz(DEFAULT_TZ), False
    return get_tz(r["tz"]), bool(r["tz_set"])


def migrate():
    """Идемпотентно: можно вызывать при каждом старте."""
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        has_users = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        if not has_users:
            log.warning("Таблицы users нет — колонки добавятся при следующем старте, когда она появится")
            return
        have = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        for col, ddl in USER_COLUMNS.items():
            if col not in have:
                c.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
                log.info("users: добавлена колонка %s", col)
        if "last_active" in have:  # одноразовый перенос старого last_active в наш unix-формат
            rows = c.execute(
                "SELECT user_id, last_active FROM users "
                "WHERE last_seen_ts IS NULL AND last_active IS NOT NULL"
            ).fetchall()
            for r in rows:
                ts = parse_ts(r["last_active"])
                if ts:
                    c.execute("UPDATE users SET last_seen_ts=? WHERE user_id=?", (ts, r["user_id"]))
