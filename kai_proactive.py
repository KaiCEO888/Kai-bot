"""Проактивность: «хей, куда пропал?» с учётом ритма человека.

Ключевые решения:
  * Тишина меряется в БОДРСТВУЮЩИХ часах человека (ночное окно в ЕГО часовом поясе вычитается).
    Иначе каждое утро после нормального сна Кай писал бы «ты где пропал».
  * Ритм = EMA пауз между СЕССИЯМИ (пауза >= 45 мин бодрствования), а не между отдельными
    сообщениями: внутри живого диалога паузы в секунды и среднее по ним ничего не значит.
  * Эскалация: максимум 3 пинга подряд без ответа (лёгкий -> теплее -> спокойное «я тут»), потом тишина,
    пока человек сам не напишет. Любое сообщение человека сбрасывает счётчик.
  * Модель видит контекст и может ответить SKIP (человек сказал, что занят/уехал/ложится спать).
  * Используем СВОИ колонки (last_seen_ts, ping_streak ...), старые last_active/avg_gap_hours не трогаем.
"""
import asyncio
import logging
import os
import random
import time
from datetime import datetime, timedelta

from aiogram.exceptions import TelegramForbiddenError

from kai_db import conn, get_tz

log = logging.getLogger("kai.proactive")

QUIET_START = int(os.getenv("KAI_QUIET_START", "23"))   # с 23:00 по местному не пишем
QUIET_END = int(os.getenv("KAI_QUIET_END", "9"))        # до 09:00 по местному не пишем
SESSION_GAP_AWAKE_H = 0.75
MIN_PING_SPACING_H = 8
CHECK_INTERVAL = 300


def is_quiet(hour: int) -> bool:
    return hour >= QUIET_START or hour < QUIET_END


def awake_hours(a_ts: float, b_ts: float, tz) -> float:
    """Часы между a и b за вычетом ночного окна (в часовом поясе человека)."""
    if b_ts <= a_ts:
        return 0.0
    a_ts = max(a_ts, b_ts - 30 * 86400)  # глубже месяца не считаем
    a, b = datetime.fromtimestamp(a_ts, tz), datetime.fromtimestamp(b_ts, tz)
    quiet = 0.0
    day = a.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < b:
        for qs, qe in ((0, QUIET_END), (QUIET_START, 24)):
            lo = max(day + timedelta(hours=qs), a)
            hi = min(day + timedelta(hours=qe), b)
            if hi > lo:
                quiet += (hi - lo).total_seconds() / 3600
        day += timedelta(days=1)
    return max((b_ts - a_ts) / 3600 - quiet, 0.0)


# ───────────────────────── хук на сообщение человека ─────────────────────────

def on_user_message(user_id: int, now: float | None = None) -> None:
    """Вызывать ПЕРВОЙ строкой в каждом хендлере сообщения человека (текст, стикер, гифка...)."""
    now = now or time.time()
    with conn() as c:
        u = c.execute(
            "SELECT tz, last_seen_ts, rhythm_hours, sessions FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        if not u:
            return
        rhythm, sessions = u["rhythm_hours"], u["sessions"] or 0
        last = u["last_seen_ts"]
        if last is None:
            sessions += 1
        else:
            gap = awake_hours(last, now, get_tz(u["tz"]))
            if gap >= SESSION_GAP_AWAKE_H:
                g = min(gap, 48.0)
                rhythm = g if not rhythm else 0.75 * rhythm + 0.25 * g
                sessions += 1
        c.execute(
            "UPDATE users SET last_seen_ts=?, rhythm_hours=?, sessions=?, ping_streak=0, snooze_until=NULL, blocked=0 "
            "WHERE user_id=?",
            (now, rhythm, sessions, user_id),
        )


# ───────────────────────── когда пинговать ─────────────────────────

def thresholds(rhythm: float | None, sessions: int) -> list[float]:
    """Пороги тишины (в бодрствующих часах) для 1-го, 2-го и 3-го пинга."""
    if sessions >= 4 and rhythm:
        base = min(max(rhythm * 2.0, 5.0), 30.0)
    else:
        base = 18.0  # мало данных: примерно «сутки без ответа»
    return [base, max(base * 2.5, 30.0), max(base * 5.0, 72.0)]


def _task(n: int, wall_h: float, rhythm: float | None) -> str:
    since = f"около {int(wall_h)} ч" if wall_h < 48 else f"{int(wall_h // 24)} дн."
    usual = f" (обычно вы общаетесь примерно раз в {int(rhythm)} ч)" if rhythm else ""
    tone = [
        "Это первое лёгкое «эй, ты куда пропал?» — просто и по-свойски, без драмы.",
        "Ты уже писал(а) раз, человек не ответил. Скажи чуть теплее: заметил, что тихо, переживаешь без трагедии.",
        "Это последнее сообщение: спокойно скажи, что ты здесь и человек может написать, когда будет настроение. Без упрёков.",
    ][n]
    return (
        f"Человек молчит уже {since}{usual}. Ты пишешь ПЕРВЫМ. {tone} "
        "Одно-два коротких предложения, как другу в мессенджере. Не извиняйся, не дави, не упрекай, "
        "не используй шаблонов вроде «как ваши дела». Если уместно, зацепись одной деталью из того, что знаешь "
        "о человеке или из последних сообщений, но не обязательно. "
        "Если из контекста видно, что человек сейчас занят, уехал, ложится спать или просил не писать — "
        "ответь ровно одним словом: SKIP."
    )


async def _tick(voice) -> None:
    now = time.time()
    with conn() as c:
        users = c.execute(
            "SELECT user_id, tz, last_seen_ts, rhythm_hours, sessions, ping_streak, last_ping_ts, snooze_until "
            "FROM users WHERE blocked=0 AND last_seen_ts IS NOT NULL AND vibe IS NOT NULL"
        ).fetchall()
    for u in users:
        try:
            await _maybe_ping(voice, u, now)
        except TelegramForbiddenError:
            with conn() as c:
                c.execute("UPDATE users SET blocked=1 WHERE user_id=?", (u["user_id"],))
        except Exception:
            log.exception("пинг пользователю %s", u["user_id"])
        await asyncio.sleep(0.05)


async def _maybe_ping(voice, u, now: float) -> None:
    uid, n = u["user_id"], u["ping_streak"] or 0
    ths = thresholds(u["rhythm_hours"], u["sessions"] or 0)
    if n >= len(ths):
        return
    if u["snooze_until"] and u["snooze_until"] > now:
        return
    if u["last_ping_ts"] and now - u["last_ping_ts"] < MIN_PING_SPACING_H * 3600:
        return
    tz = get_tz(u["tz"])
    if is_quiet(datetime.fromtimestamp(now, tz).hour):
        return
    need = ths[n] * random.Random(uid * 7 + n).uniform(0.85, 1.15)  # стабильный «разброс» на человека
    if awake_hours(u["last_seen_ts"], now, tz) < need:
        return
    with conn() as c:  # не пинговать прямо перед запланированным напоминанием
        soon = c.execute(
            "SELECT 1 FROM reminders WHERE user_id=? AND status='pending' AND due_ts BETWEEN ? AND ?",
            (uid, now, now + 1800),
        ).fetchone()
    if soon:
        return

    wall_h = (now - u["last_seen_ts"]) / 3600
    text = await voice.say(uid, _task(n, wall_h, u["rhythm_hours"]), stickers=True, temperature=0.95, max_tokens=120)
    import kai_stickers
    clean, tag = kai_stickers.split_tag(text)

    if not clean or clean.strip().upper().startswith("SKIP"):
        with conn() as c:
            c.execute("UPDATE users SET snooze_until=? WHERE user_id=?", (now + 24 * 3600, uid))
        return

    with conn() as c:  # человек мог написать, пока генерировали
        cur = c.execute("SELECT last_seen_ts FROM users WHERE user_id=?", (uid,)).fetchone()
    if not cur or cur["last_seen_ts"] != u["last_seen_ts"]:
        return

    await voice.send(uid, clean, tag if random.random() < 0.4 else None, force_sticker=True)
    with conn() as c:
        c.execute("UPDATE users SET ping_streak=ping_streak+1, last_ping_ts=? WHERE user_id=?", (time.time(), uid))


async def proactive_loop(voice, interval: int = CHECK_INTERVAL) -> None:
    await asyncio.sleep(30)  # дать боту подняться
    while True:
        try:
            await _tick(voice)
        except Exception:
            log.exception("proactive_loop")
        await asyncio.sleep(interval)
