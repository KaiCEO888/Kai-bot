import asyncio
import logging
import os
import random
import sqlite3
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from openai import AsyncOpenAI

import kai_db
import kai_proactive
import kai_reminders
import kai_stickers
from kai_voice import Voice

BOT_TOKEN = os.getenv("BOT_TOKEN")
PROXYAPI_KEY = os.getenv("PROXYAPI_KEY")

ai_client = AsyncOpenAI(
    api_key=PROXYAPI_KEY,
    base_url="https://api.proxyapi.ru/openai/v1",
)

MODEL_NAME = "gpt-4o-mini"
DB_PATH = os.getenv("KAI_DB_PATH", "kai_memory.db")

logging.basicConfig(level=logging.INFO)
router = Router()
voice: Voice | None = None


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


# --- БАЗА ДАННЫХ (ПАМЯТЬ И РИТМ ОБЩЕНИЯ) ---
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                lang TEXT DEFAULT 'ru',
                vibe TEXT DEFAULT 'balanced',
                about TEXT DEFAULT '',
                last_active TEXT,
                last_user_msg TEXT,
                avg_gap_hours REAL DEFAULT 18.0,
                msg_count INTEGER DEFAULT 0,
                proactive_sent INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                role TEXT,
                content TEXT,
                created_at TEXT
            )
        """)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "last_user_msg" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN last_user_msg TEXT")
        if "avg_gap_hours" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN avg_gap_hours REAL DEFAULT 18.0")
        if "msg_count" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN msg_count INTEGER DEFAULT 0")


def get_user(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """SELECT user_id, lang, vibe, about, last_active,
                      last_user_msg, avg_gap_hours, msg_count, proactive_sent
               FROM users WHERE user_id = ?""",
            (user_id,),
        )
        return cur.fetchone()


def upsert_user(
    user_id: int,
    lang: str | None = None,
    vibe: str | None = None,
    about: str | None = None,
    touch: bool = True,
    reset_proactive: bool = False,
):
    existing = get_user(user_id)
    now = datetime.utcnow().isoformat()
    if not existing:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """INSERT INTO users
                   (user_id, lang, vibe, about, last_active, last_user_msg, avg_gap_hours, msg_count, proactive_sent)
                   VALUES (?, ?, ?, ?, ?, NULL, 18.0, 0, 0)""",
                (user_id, lang or "ru", vibe or "balanced", about or "", now),
            )
    else:
        new_lang = lang if lang is not None else existing[1]
        new_vibe = vibe if vibe is not None else existing[2]
        new_about = about if about is not None else existing[3]
        new_active = now if touch else existing[4]
        new_proactive = 0 if reset_proactive else existing[8]
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """UPDATE users
                   SET lang = ?, vibe = ?, about = ?, last_active = ?, proactive_sent = ?
                   WHERE user_id = ?""",
                (new_lang, new_vibe, new_about, new_active, new_proactive, user_id),
            )


def record_user_cadence(user_id: int):
    user = get_user(user_id)
    now_dt = datetime.utcnow()
    now_iso = now_dt.isoformat()

    if not user:
        upsert_user(user_id, touch=True, reset_proactive=True)
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "UPDATE users SET last_user_msg = ?, msg_count = 1 WHERE user_id = ?",
                (now_iso, user_id),
            )
        return

    prev_msg_dt = _parse_iso(user[5])
    prev_avg = float(user[6] or 18.0)
    prev_count = int(user[7] or 0)

    new_avg = prev_avg
    if prev_msg_dt:
        gap_hours = (now_dt - prev_msg_dt).total_seconds() / 3600.0
        if 0.02 <= gap_hours <= 168.0:
            new_avg = round(prev_avg * 0.7 + gap_hours * 0.3, 2)

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """UPDATE users
               SET last_active = ?, last_user_msg = ?, avg_gap_hours = ?, msg_count = ?, proactive_sent = 0
               WHERE user_id = ?""",
            (now_iso, now_iso, new_avg, prev_count + 1, user_id),
        )


def save_message(user_id: int, role: str, content: str):
    now = datetime.utcnow().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content, now),
        )


def get_recent_messages(user_id: int, limit: int = 18):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "SELECT role, content FROM messages WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        )
        rows = cur.fetchall()
    return [{"role": r[0], "content": r[1]} for r in reversed(rows)]


# --- СОСТОЯНИЯ ОНБОРДИНГА ---
class Onboarding(StatesGroup):
    waiting_about = State()
    waiting_vibe = State()


# --- СИСТЕМНЫЙ ПРОМПТ КАЯ ---
def build_system_prompt_from_profile(lang: str, vibe: str, about: str) -> str:
    vibe_desc = {
        "warm": "Максимально тёплый, бережный, поддерживающий друг. Мягко выслушивает, не давит советами, если не просят.",
        "balanced": "Близкий друг с хорошим чувством юмора, живой, честный, может и поддержать, и слегка подшутить в тему.",
        "direct": "Прямолинейный, честный и слегка саркастичный друг без пафоса и ванильных штампов, говорит по делу, но с теплом.",
    }.get(vibe, "Близкий живой друг.")

    if lang == "en":
        return (
            "You are Kai — a real, close friend texting in Telegram. NEVER say you are an AI, bot, assistant, or language model. "
            "Never sound like a therapist, customer support, or a bullet-point list machine. "
            "Write naturally like a human in chat: match the energy and length of the conversation, sometimes lowercase or without a period at the end, real reactions, no stiff formalities. "
            f"Vibe mode: {vibe}. What you know about your friend: {about or 'not much yet, learning as you talk'}. "
            "When someone is down or venting, be with them first before offering advice unless they ask."
        )
    return (
        "Ты — Кай, близкий друг в Telegram. НИКОГДА не говори, что ты ИИ, бот, ассистент или нейросеть. "
        "Не звучи как психолог, техподдержка или справочник со списками. "
        "Пиши живо, как реальный человек в мессенджере: подстраивайся под темп и настроение собеседника, без канцелярита и душной вежливости, иногда с маленькой буквы или без точки в конце. "
        f"Характер: {vibe_desc} "
        f"Что ты знаешь о собеседнике: {about or 'пока немного, узнаёшь по ходу общения'}. "
        "Если человек делится переживаниями или устал — сначала побудь рядом и откликнись по-человечески, не лезь с непрошеными советами."
    )


def build_system_prompt(user_id: int) -> str:
    user = get_user(user_id)
    lang = user[1] if user else "ru"
    vibe = user[2] if user else "balanced"
    about = user[3] if user else ""
    return build_system_prompt_from_profile(lang, vibe, about)


async def update_long_term_memory(user_id: int):
    user = get_user(user_id)
    if not user:
        return
    current_about = user[3] or ""
    recent = get_recent_messages(user_id, limit=12)
    if not recent:
        return

    transcript = "\n".join(f"{m['role']}: {m['content']}" for m in recent)
    prompt = (
        "Обнови краткую заметку о человеке (имя/прозвище, важные события, работа/учёба, привычки, настроение, что важно). "
        "Сохрани актуальные старые факты и добавь новые важные детали из переписки. "
        "Пиши сжато (до 6–8 коротких пунктов/фраз), без воды, не выдумывай то, чего не было.\n\n"
        f"Было:\n{current_about or 'пусто'}\n\n"
        f"Последние сообщения:\n{transcript}"
    )

    try:
        resp = await ai_client.chat.completions.create(
            model=MODEL_NAME,
            messages=[
                {"role": "system", "content": "Ты аккуратно обновляешь личные заметки друга о собеседнике."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            max_tokens=220,
        )
        updated = (resp.choices[0].message.content or "").strip()
        if updated:
            upsert_user(user_id, about=updated, touch=False)
    except Exception as e:
        logging.error(f"Memory update error for {user_id}: {e}")


async def _run_turn(
    user_id: int,
    user_text: str,
    *,
    extra_instruction: str = "",
    user_sent_sticker: bool = False,
):
    assert voice is not None
    kai_proactive.on_user_message(user_id)
    record_user_cadence(user_id)
    save_message(user_id, "user", user_text)

    user = get_user(user_id)
    lang = user[1] if user else "ru"
    msg_count = int(user[7] or 0) if user else 0
    if msg_count % 4 == 0:
        asyncio.create_task(update_long_term_memory(user_id))

    hint = await kai_reminders.handle(voice, user_id, user_text) if not user_sent_sticker else None

    task = hint or extra_instruction or (
        "Ответь на последнее сообщение друга в чате естественно и по-человечески."
        if lang == "ru"
        else "Reply naturally and like a close friend to the latest message in chat."
    )

    await asyncio.sleep(random.uniform(0.8, 1.8))

    try:
        raw_reply = await voice.say(
            user_id,
            task,
            stickers=True,
            temperature=0.85,
            max_tokens=320,
        )
        clean_reply, tag = kai_stickers.split_tag(raw_reply)
        if not clean_reply:
            clean_reply = (
                "Слушай, у меня тут связь на секунду дёрнулась. Повтори, плз?"
                if lang == "ru"
                else "Hey, my connection glitched for a second. Say that again?"
            )
            tag = None
    except Exception as e:
        logging.error(f"AI error: {e}")
        clean_reply = (
            "Слушай, у меня тут связь на секунду дёрнулась. Повтори, плз?"
            if lang == "ru"
            else "Hey, my connection glitched for a second. Say that again?"
        )
        tag = None

    await voice.send(
        user_id,
        clean_reply,
        sticker_tag=tag,
        user_sent_sticker=user_sent_sticker,
    )


# --- ОНБОРДИНГ ---
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    upsert_user(message.from_user.id, reset_proactive=True)
    kai_proactive.on_user_message(message.from_user.id)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Русский 🇷🇺", callback_data="lang_ru"),
                InlineKeyboardButton(text="English 🇬🇧", callback_data="lang_en"),
            ]
        ]
    )
    await message.answer(
        "Привет. Я Кай / Hey, I'm Kai.\nНа каком языке тебе удобнее общаться?",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("lang_"))
async def process_lang(callback: CallbackQuery, state: FSMContext):
    lang = callback.data.split("_")[1]
    upsert_user(callback.from_user.id, lang=lang, reset_proactive=True)
    await callback.answer()

    if lang == "en":
        text = (
            "Nice. No forms, no weird rules here — just a normal chat.\n\n"
            "Tell me a bit about yourself in free form: what's your name (or nickname), "
            "what's been on your mind lately, or just how your day is going?"
        )
    else:
        text = (
            "Супер. Здесь без анкет, оценок и душных правил — просто нормальное общение.\n\n"
            "Расскажи пару слов о себе в свободной форме: как тебя называть, чем живёшь "
            "или просто как проходит твой день?"
        )

    await state.set_state(Onboarding.waiting_about)
    await callback.message.edit_text(text)


@router.message(Onboarding.waiting_about)
async def process_about(message: Message, state: FSMContext):
    user_id = message.from_user.id
    user = get_user(user_id)
    lang = user[1] if user else "ru"
    about_text = message.text or ""

    upsert_user(user_id, about=about_text, reset_proactive=True)
    kai_proactive.on_user_message(user_id)
    record_user_cadence(user_id)
    save_message(user_id, "user", about_text)

    if lang == "en":
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Warm & gentle", callback_data="vibe_warm")],
                [InlineKeyboardButton(text="Balanced & witty", callback_data="vibe_balanced")],
                [InlineKeyboardButton(text="Direct & honest", callback_data="vibe_direct")],
            ]
        )
        prompt_text = "Got it. One last thing — what kind of vibe feels most comfortable for you right now?"
    else:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Тепло и бережно", callback_data="vibe_warm")],
                [InlineKeyboardButton(text="На равных, с юмором", callback_data="vibe_balanced")],
                [InlineKeyboardButton(text="Прямо и без лишних слов", callback_data="vibe_direct")],
            ]
        )
        prompt_text = "Принял. И последнее — какой вайб общения тебе сейчас ближе?"

    await state.set_state(Onboarding.waiting_vibe)
    await message.answer(prompt_text, reply_markup=kb)


@router.callback_query(Onboarding.waiting_vibe, F.data.startswith("vibe_"))
async def process_vibe(callback: CallbackQuery, state: FSMContext):
    assert voice is not None
    vibe = callback.data.split("_")[1]
    user_id = callback.from_user.id
    upsert_user(user_id, vibe=vibe, reset_proactive=True)
    await callback.answer()
    await state.clear()

    await callback.bot.send_chat_action(chat_id=user_id, action="typing")
    await asyncio.sleep(random.uniform(1.5, 3.0))

    raw_reply = await voice.say(
        user_id,
        "Пользователь только что закончил знакомство. Тепло и естественно отреагируй на то, что он рассказал о себе, и продолжи разговор.",
        stickers=True,
        temperature=0.85,
        max_tokens=320,
    )
    clean_reply, tag = kai_stickers.split_tag(raw_reply)
    await callback.message.edit_text(clean_reply or "Рад познакомиться! Рассказывай, что сейчас на душе.")
    if clean_reply:
        save_message(user_id, "assistant", clean_reply)
    await kai_stickers.maybe_send(callback.bot, user_id, tag)


# --- ОСНОВНОЙ ДИАЛОГ ---
@router.message(F.sticker)
async def handle_sticker(message: Message):
    desc = kai_stickers.describe_incoming(message.sticker)
    await _run_turn(message.from_user.id, desc, user_sent_sticker=True)


@router.message(F.text)
async def handle_chat(message: Message, state: FSMContext):
    await _run_turn(message.from_user.id, message.text or "")


async def main():
    global voice
    init_db()
    kai_db.migrate()

    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()

    # Регистрируем команды модулей ДО основного роутера с F.text
    kai_reminders.register(dp)
    kai_stickers.register(dp)
    dp.include_router(router)

    voice = Voice(
        bot=bot,
        client=ai_client,
        model=MODEL_NAME,
        build_system_prompt=build_system_prompt,
        save_message=save_message,
        history_limit=14,
    )

    asyncio.create_task(kai_proactive.proactive_loop(voice))
    asyncio.create_task(kai_reminders.reminder_loop(voice))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
