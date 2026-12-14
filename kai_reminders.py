"""Напоминания по просьбе.

Поток:
  1. В обычном сообщении есть «напомни…» (дешёвый regex-фильтр) -> один вызов LLM в JSON-режиме
     разбирает «что» и «когда». Относительное время («через 2 часа») считает КОД, а не модель.
  2. Напоминание сохраняется в SQLite (переживает перезапуск Bothost).
  3. Фоновый цикл каждые ~15 сек берёт просроченные pending, атомарно «захватывает» их
     и просит Кая сформулировать сообщение в его стиле. Если LLM упала — уходит запасной текст,
     напоминание не теряется.
  4. handle() возвращает СЛУЖЕБНУЮ подсказку для твоего обычного ответа Кая («подтверди коротко…»),
     так подтверждение звучит в характере, без шаблонов.
"""
import asyncio
import json
import logging
import re
import time
from datetime import datetime

from aiogram import F
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from kai_db import conn, get_tz, user_tz_info

log = logging.getLogger("kai.reminders")

TRIGGER = re.compile(r"напомн|remind", re.I)
MAX_PENDING = 20
MAX_AHEAD_DAYS = 366
MAX_ATTEMPTS = 3

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]

PARSE_SYSTEM = """Ты разбираешь сообщение из личного чата. Определи, просит ли человек напомнить ЕМУ о чём-то в будущем.
Сейчас у человека: {NOW} ({WEEKDAY}), часовой пояс {TZ}.
Верни ТОЛЬКО JSON такого вида:
{"is_reminder": true|false, "text": "что напомнить, коротко, без слова «напомни»", "relative_minutes": число|null, "due_local": "YYYY-MM-DDTHH:MM"|null, "ask": "короткий уточняющий вопрос"|null}
Правила:
- «через 2 часа», «через полчаса», «через 10 минут» -> relative_minutes (переведи в минуты), due_local = null.
- Конкретное время/дата -> due_local по местному времени человека. «в 19:00» — сегодня, если время ещё не прошло, иначе завтра. «завтра в 8» — завтра 08:00. Дни недели считай от текущей даты (ближайший будущий).
- Размытые слова: утром = 09:00, днём = 14:00, после обеда = 15:00, вечером = 19:00.
- Если времени нет совсем («напомни про Сашу»), или оно неоднозначно («ночью», «на выходных», «скоро», «завтра» без времени) -> is_reminder = true, relative_minutes и due_local = null, в ask — короткий вопрос на языке человека.
- Если это не просьба напомнить (разговор о напоминаниях вообще, прошедшее время, просьба напомнить кому-то другому) -> is_reminder = false.
- В text сохрани суть как задачу: «выпить таблетки», «написать Саше», «проверить духовку»."""

HINT_OK = (
    "Человек попросил напомнить: «{what}» — {when}. Напоминание сохранено, ты сам напишешь в это время. "
    "Коротко, по-дружески подтверди (одна-две фразы), не пересказывай формально.{tznote}"
)
HINT_TZ = (
    " Время посчитано по Москве. Если у человека другой часовой пояс, между делом предложи команду /tz "
    "(один раз, без нажима)."
)
HINT_ASK = (
    "Человек просит напоминание, но не хватает деталей. Спроси коротко и естественно, в своём стиле. "
    "Смысл вопроса: {q}"
)
HINT_PAST = "Человек просит напоминание на время, которое уже прошло. Мягко переспроси, на какое время поставить."
HINT_FAR = "Человек просит напоминание больше чем на год вперёд. Скажи, что так далеко не берёшься, предложи ближе."
HINT_LIMIT = "У человека уже слишком много активных напоминаний (20). Скажи, что пора разобрать старые, подскажи команду /reminders."

TZ_CHOICES = {
    "Europe/Kaliningrad": "Калининград (МСК−1)",
    "Europe/Moscow": "Москва (МСК)",
    "Europe/Samara": "Самара (МСК+1)",
    "Asia/Yekaterinburg": "Екатеринбург (МСК+2)",
    "Asia/Omsk": "Омск (МСК+3)",
    "Asia/Novosibirsk": "Новосибирск / Красноярск (МСК+4)",
    "Asia/Irkutsk": "Иркутск (МСК+5)",
    "Asia/Yakutsk": "Якутск (МСК+6)",
    "Asia/Vladivostok": "Владивосток (МСК+7)",
}


# ───────────────────────── разбор просьбы ─────────────────────────

async def _llm_json(voice, system: str, user: str) -> dict:
    kwargs = dict(
        model=voice.model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        temperature=0,
        max_tokens=250,
    )
    try:
        r = await voice.client.chat.completions.create(**kwargs, response_format={"type": "json_object"})
    except Exception:  # прокси может не поддержать response_format
        r = await voice.client.chat.completions.create(**kwargs)
    raw = r.choices[0].message.content or "{}"
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", raw, re.S)
        return json.loads(m.group(0)) if m else {}


def fmt_when(due_ts: float, tz, now: float) -> str:
    due, cur = datetime.fromtimestamp(due_ts, tz), datetime.fromtimestamp(now, tz)
    days = (due.date() - cur.date()).days
    hm = due.strftime("%H:%M")
    if days == 0:
        return f"сегодня в {hm}"
    if days == 1:
        return f"завтра в {hm}"
    return f"{due.day} {MONTHS[due.month - 1]} в {hm}"


async def handle(voice, user_id: int, text: str) -> str | None:
    """None — это не просьба о напоминании (обычный ответ). Строка — служебная подсказка для ответа Кая."""
    if not TRIGGER.search(text or ""):
        return None
    tz, tz_set = user_tz_info(user_id)
    now = time.time()
    local = datetime.fromtimestamp(now, tz)
    system = (
        PARSE_SYSTEM.replace("{NOW}", local.strftime("%Y-%m-%d %H:%M"))
        .replace("{WEEKDAY}", WEEKDAYS[local.weekday()])
        .replace("{TZ}", getattr(tz, "key", str(tz)))
    )
    try:
        data = await _llm_json(voice, system, text)
    except Exception:
        log.exception("не удалось разобрать напоминание")
        return None
    if not data.get("is_reminder"):
        return None

    what = (data.get("text") or "").strip()
    due = None
    rel = data.get("relative_minutes")
    if isinstance(rel, (int, float)) and rel > 0:
        due = now + rel * 60
    elif data.get("due_local"):
        try:
            due = datetime.fromisoformat(data["due_local"]).replace(tzinfo=tz).timestamp()
        except (ValueError, TypeError):
            due = None

    if not what or due is None:
        return HINT_ASK.format(q=data.get("ask") or "когда именно напомнить и о чём")
    if due < now + 30:
        return HINT_PAST
    if due > now + MAX_AHEAD_DAYS * 86400:
        return HINT_FAR

    with conn() as c:
        pending = c.execute(
            "SELECT COUNT(*) n FROM reminders WHERE user_id=? AND status='pending'", (user_id,)
        ).fetchone()["n"]
        if pending >= MAX_PENDING:
            return HINT_LIMIT
        dup = c.execute(
            "SELECT 1 FROM reminders WHERE user_id=? AND status='pending' AND text=? AND ABS(due_ts-?)<60",
            (user_id, what, due),
        ).fetchone()
        if not dup:
            c.execute(
                "INSERT INTO reminders(user_id, text, due_ts, created_ts) VALUES(?,?,?,?)",
                (user_id, what, due, now),
            )
    return HINT_OK.format(what=what, when=fmt_when(due, tz, now), tznote="" if tz_set else HINT_TZ)


# ───────────────────────── доставка ─────────────────────────

async def _deliver(voice, r) -> None:
    now = time.time()
    late_min = int((now - r["due_ts"]) / 60)
    ago_min = int((now - r["created_ts"]) / 60)
    task = (
        f"Сейчас время напомнить человеку: «{r['text']}». Он сам просил об этом (около {ago_min} мин назад). "
        "Напиши короткое живое сообщение-напоминание в своём стиле, 1–2 предложения, без официоза. "
        "Суть напоминания должна быть понятна сразу."
    )
    if late_min >= 10:
        task += f" Ты опоздал примерно на {late_min} мин — можешь коротко это признать, если уместно."
    try:
        text = await voice.say(r["user_id"], task, temperature=0.9, max_tokens=120)
    except Exception:
        log.exception("LLM недоступна, шлю запасной текст")
        text = ""
    await voice.send(r["user_id"], text or f"Эй, напоминаю: {r['text']}")


async def _tick(voice) -> None:
    now = time.time()
    with conn() as c:
        due = c.execute(
            "SELECT * FROM reminders WHERE status='pending' AND due_ts<=? ORDER BY due_ts LIMIT 25", (now,)
        ).fetchall()
    for r in due:
        with conn() as c:  # атомарный захват: второй цикл/процесс не отправит дубль
            got = c.execute(
                "UPDATE reminders SET status='sending', attempts=attempts+1 WHERE id=? AND status='pending'",
                (r["id"],),
            ).rowcount
        if got != 1:
            continue
        try:
            await _deliver(voice, r)
            status, new_due = "sent", r["due_ts"]
        except TelegramForbiddenError:
            status, new_due = "failed", r["due_ts"]
            with conn() as c:
                c.execute("UPDATE users SET blocked=1 WHERE user_id=?", (r["user_id"],))
        except Exception:
            log.exception("напоминание %s не отправилось", r["id"])
            if r["attempts"] + 1 >= MAX_ATTEMPTS:
                status, new_due = "failed", r["due_ts"]
            else:
                status, new_due = "pending", time.time() + 60
        with conn() as c:
            c.execute("UPDATE reminders SET status=?, due_ts=? WHERE id=?", (status, new_due, r["id"]))


async def reminder_loop(voice, interval: int = 15) -> None:
    with conn() as c:  # после падения во время отправки: вернуть зависшие обратно в очередь
        c.execute("UPDATE reminders SET status='pending' WHERE status='sending'")
    while True:
        try:
            await _tick(voice)
        except Exception:
            log.exception("reminder_loop")
        await asyncio.sleep(interval)


# ───────────────────────── команды пользователя ─────────────────────────

async def cmd_reminders(message: Message):
    uid = message.from_user.id
    tz, _ = user_tz_info(uid)
    now = time.time()
    with conn() as c:
        rows = c.execute(
            "SELECT id, text, due_ts FROM reminders WHERE user_id=? AND status='pending' ORDER BY due_ts", (uid,)
        ).fetchall()
    if not rows:
        await message.answer("Пока ничего не жду. Просто скажи «напомни…» 🙂", parse_mode=None)
        return
    lines = [f"{r['id']}. {fmt_when(r['due_ts'], tz, now)} — {r['text']}" for r in rows]
    await message.answer("Что я помню:\n" + "\n".join(lines) + "\n\nУдалить: /delremind номер", parse_mode=None)


async def cmd_delremind(message: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await message.answer("Напиши так: /delremind номер (номера в /reminders)", parse_mode=None)
        return
    with conn() as c:
        n = c.execute(
            "UPDATE reminders SET status='cancelled' WHERE id=? AND user_id=? AND status='pending'",
            (int(arg), message.from_user.id),
        ).rowcount
    await message.answer("Убрал." if n else "Такого напоминания нет.", parse_mode=None)


def _tz_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=f"tz:{name}")]
                         for name, label in TZ_CHOICES.items()]
    )


async def cmd_tz(message: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(arg)
        except Exception:
            await message.answer("Не знаю такой пояс. Выбери кнопкой 👇", reply_markup=_tz_keyboard(), parse_mode=None)
            return
        _save_tz(message.from_user.id, arg)
        await message.answer(f"Ок, твой пояс: {arg}", parse_mode=None)
        return
    await message.answer("Какой у тебя часовой пояс? Нужен, чтобы напоминания приходили вовремя.",
                         reply_markup=_tz_keyboard(), parse_mode=None)


def _save_tz(user_id: int, name: str) -> None:
    with conn() as c:
        c.execute("UPDATE users SET tz=?, tz_set=1 WHERE user_id=?", (name, user_id))


async def cb_tz(call: CallbackQuery):
    name = (call.data or "")[3:]
    if name not in TZ_CHOICES:
        await call.answer()
        return
    _save_tz(call.from_user.id, name)
    await call.message.edit_text(f"Запомнил: {TZ_CHOICES[name]} 👌", parse_mode=None)
    await call.answer()


def register(dp):
    """Регистрировать СРАЗУ после создания dp, до твоих хендлеров."""
    dp.message.register(cmd_reminders, Command("reminders"))
    dp.message.register(cmd_delremind, Command("delremind"))
    dp.message.register(cmd_tz, Command("tz"))
    dp.callback_query.register(cb_tz, F.data.startswith("tz:"))
