import asyncio
import logging
import os
import random
import sqlite3
from datetime import datetime, timedelta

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

# Настройки из переменных окружения Bothost
BOT_TOKEN = os.getenv("BOT_TOKEN")
PROXYAPI_KEY = os.getenv("PROXYAPI_KEY")

# Клиент ProxyAPI (совместим с форматом OpenAI)
ai_client = AsyncOpenAI(
    api_key=PROXYAPI_KEY,
    base_url="https://api.proxyapi.ru/openai/v1",
)

# Быстрая, живая и недорогая модель для дружеской переписки
MODEL_NAME = "gpt-4o-mini"
DB_PATH = "kai_memory.db"

logging.basicConfig(level=logging.INFO)
router = Router()


# --- БАЗА ДАННЫХ (ПАМЯТЬ КАЯ) ---
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                lang TEXT DEFAULT 'ru',
                vibe TEXT DEFAULT 'balanced',
                about TEXT DEFAULT '',
                last_active TEXT,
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


def get_user(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "SELECT user_id, lang, vibe, about, last_active, proactive_sent FROM users WHERE user_id = ?",
            (user_id,),
        )
        return cur.fetchone()


def upsert_user(user_id: int, lang=None, vibe=None, about=None, touch=True, reset_proactive=False):
    existing = get_user(user_id)
    now = datetime.utcnow().isoformat()
    if not existing:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT INTO users (user_id, lang, vibe, about, last_active, proactive_sent) VALUES (?, ?, ?, ?, ?, 0)",
                (user_id, lang or "ru", vibe or "balanced", about or "", now),
            )
    else:
        new_lang = lang if lang is not None else existing[1]
        new_vibe = vibe if vibe is not None else existing[2]
        new_about = about if about is not None else existing[3]
        new_active = now if touch else existing[4]
        new_proactive = 0 if reset_proactive else existing[5]
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """UPDATE users
                   SET lang = ?, vibe = ?, about = ?, last_active = ?, proactive_sent = ?
                   WHERE user_id = ?""",
                (new_lang, new_vibe, new_about, new_active, new_proactive, user_id),
            )


def save_message(user_id: int, role: str, content: str):
    now = datetime.utcnow().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (user_id, role, content, now),
        )


def get_recent_messages(user_id: int, limit: int = 16):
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
def build_system_prompt(lang: str, vibe: str, about: str) -> str:
    vibe_desc = {
        "warm": "Максимально теплый, бережный, поддерживающий друг. Мягко выслушивает, не давит советами, если не просят.",
        "balanced": "Близкий друг с хорошим чувством юмора, живой, честный, может и поддержать, и слегка подшутить в тему.",
        "direct": "Прямолинейный, честный и слегка саркастичный друг без розовых соплей, говорит по делу, но с теплом.",
    }.get(vibe, "Близкий живой друг.")

    if lang == "en":
        return (
            "You are Kai — a real, close friend texting in Telegram. NEVER say you are an AI, bot, or language model. "
            "Never act like a formal therapist or give bullet-point lectures. Write naturally like a human in chat: "
            "short-to-medium messages, lowercase is fine sometimes, casual phrasing, genuine empathy and wit. "
            f"Vibe mode: {vibe}. User context: {about or 'not shared yet'}. "
            "Ask natural follow-up questions occasionally, remember details they shared earlier."
        )
    return (
        "Ты — Кай, близкий друг в Telegram. НИКОГДА не говори, что ты ИИ, бот, ассистент или нейросеть. "
        "Не веди себя как формальный психолог и не пиши длинные лекции со списками. "
        "Общайся как живой человек в мессенджере: естественные фразы, разная длина сообщений, иногда без заглавных букв или точек в конце, живая реакция. "
        f"Стиль общения: {vibe_desc} "
        f"Что ты знаешь о собеседнике: {about or 'пока немного, узнаешь в процессе'}. "
        "Если человеку тяжело — сначала будь рядом и пойми его, не лезь с непрошеными советами."
    )


async def generate_kai_reply(user_id: int, extra_instruction: str = "") -> str:
    user = get_user(user_id)
    lang = user[1] if user else "ru"
    vibe = user[2] if user else "balanced"
    about = user[3] if user else ""

    messages = [{"role": "system", "content": build_system_prompt(lang, vibe, about)}]
    messages.extend(get_recent_messages(user_id, limit=16))
    if extra_instruction:
        messages.append({"role": "system", "content": extra_instruction})

    try:
        resp = await ai_client.chat.completions.create(
            model=MODEL_NAME,
            messages=messages,
            temperature=0.85,
            max_tokens=350,
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        logging.error(f"AI error: {e}")
        return "Слушай, у меня тут связь подвисла на секунду. Напиши еще раз?" if lang == "ru" else "Hey, my connection glitched for a sec. Say that again?"


# --- ОНБОРДИНГ ---
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    upsert_user(message.from_user.id, reset_proactive=True)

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
            "Расскажи пару слов о себе в свободной форме: как тебя называть, чем живешь "
            "или просто как проходит твой день?"
        )

    await state.set_state(Onboarding.waiting_about)
    await callback.message.edit_text(text)


@router.message(Onboarding.waiting_about)
async def process_about(message: Message, state: FSMContext):
    user = get_user(message.from_user.id)
    lang = user[1] if user else "ru"
    about_text = message.text or ""

    upsert_user(message.from_user.id, about=about_text, reset_proactive=True)
    save_message(message.from_user.id, "user", about_text)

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
    vibe = callback.data.split("_")[1]
    user_id = callback.from_user.id
    upsert_user(user_id, vibe=vibe, reset_proactive=True)
    await callback.answer()
    await state.clear()

    await callback.bot.send_chat_action(chat_id=user_id, action="typing")
    await asyncio.sleep(random.uniform(1.5, 3.0))

    reply = await generate_kai_reply(
        user_id,
        extra_instruction="Пользователь только что закончил знакомство. Тепло и естественно отреагируй на то, что он рассказал о себе, и продолжи разговор.",
    )
    save_message(user_id, "assistant", reply)
    await callback.message.edit_text(reply)


# --- ОСНОВНОЙ ДИАЛОГ С УМНОЙ ЗАДЕРЖКОЙ ---
@router.message(F.text)
async def handle_chat(message: Message, state: FSMContext):
    user_id = message.from_user.id
    if not get_user(user_id):
        upsert_user(user_id)

    upsert_user(user_id, reset_proactive=True)
    save_message(user_id, "user", message.text)

    # Имитация живой паузы перед прочтением и набором текста
    await asyncio.sleep(random.uniform(1.0, 2.5))
    await message.bot.send_chat_action(chat_id=user_id, action="typing")

    reply = await generate_kai_reply(user_id)

    # Задержка пропорциональна длине ответа (чтобы выглядело как реальный набор)
    typing_delay = min(max(len(reply) * 0.03, 1.5), 5.0)
    await asyncio.sleep(typing_delay)

    save_message(user_id, "assistant", reply)
    await message.answer(reply)


# --- ПРОАКТИВНЫЕ СООБЩЕНИЯ (ЕСЛИ ДАВНО НЕ ПИСАЛ) ---
async def proactive_loop(bot: Bot):
    while True:
        await asyncio.sleep(1800)  # Проверка каждые 30 минут
        try:
            cutoff = (datetime.utcnow() - timedelta(hours=18)).isoformat()
            with sqlite3.connect(DB_PATH) as conn:
                cur = conn.execute(
                    "SELECT user_id FROM users WHERE last_active < ? AND proactive_sent = 0",
                    (cutoff,),
                )
                inactive_users = [row[0] for row in cur.fetchall()]

            for uid in inactive_users:
                msg = await generate_kai_reply(
                    uid,
                    extra_instruction="Собеседник не писал уже около суток. Напиши короткое, ненавязчивое, теплое сообщение первым — просто узнать как дела или вспомнить деталь из прошлого разговора.",
                )
                await bot.send_message(uid, msg)
                save_message(uid, "assistant", msg)
                with sqlite3.connect(DB_PATH) as conn:
                    conn.execute("UPDATE users SET proactive_sent = 1 WHERE user_id = ?", (uid,))
        except Exception as e:
            logging.error(f"Proactive loop error: {e}")


async def main():
    init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    asyncio.create_task(proactive_loop(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
