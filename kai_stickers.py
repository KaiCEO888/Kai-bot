"""Умные стикеры Кая.

Идея: у каждого стикера в БД есть ТЕГ эмоции (laugh, support, hello ...), а не голый file_id.
Модель выбирает не стикер, а тег: в конце ответа пишет [[sticker:laugh]].
Код сам подбирает подходящий стикер этого тега (с ротацией, чтобы не повторяться)
и сам решает, можно ли слать (антиспам). Модель не может выбрать несуществующий стикер.
"""
import logging
import os
import random
import re
import time

from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from kai_db import conn

log = logging.getLogger("kai.stickers")

ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}
MIN_GAP = int(os.getenv("KAI_STICKER_GAP", "4"))  # минимум ответов Кая между стикерами

# тег -> как объяснить модели, когда его использовать
TAGS = {
    "hello": "поздороваться, начало разговора",
    "bye": "попрощаться, пожелать спокойной ночи",
    "happy": "радость, довольство, позитив",
    "laugh": "смешно, шутка, ржака",
    "love": "тепло, нежность, благодарность",
    "hug": "обнять, поддержать по-дружески",
    "support": "подбодрить, «держись», «ты справишься»",
    "sad": "грусть, сочувствие",
    "surprise": "удивление, «ого», шок",
    "think": "задумался, сомнение, «хм»",
    "agree": "согласен, ок, принято, молодец",
    "cool": "круто, огонь, самодовольная ухмылка",
    "tired": "устал, сонный",
    "angry": "злость, возмущение (в шутку)",
    "facepalm": "фейспалм, закатить глаза, «ну ты даёшь»",
    "party": "праздник, победа, поздравление",
}

_EMOJI_GROUPS = {
    "hello": "👋 🙋 🙋‍♂ 🙋‍♀",
    "bye": "🌙 🌛 🫡 ✌",
    "happy": "😊 😄 🙂 😁 😃 ☺ 😌 😀",
    "laugh": "😂 🤣 😆 😹 😅",
    "love": "❤ 😍 🥰 😘 💕 💖 💘 😻 💗",
    "hug": "🤗 🫂",
    "support": "💪 🙏 🫶 🌈 🍀",
    "sad": "😢 😭 😞 😔 🥺 😿 💔",
    "surprise": "😮 😲 🤯 😳 😱 🙀 🤩",
    "think": "🤔 🧐 🤨",
    "agree": "👍 👌 ✅ 💯 🙌 👏",
    "cool": "😎 🔥 🤙 😏",
    "tired": "😴 🥱 💤 😪",
    "angry": "😡 😠 🤬 😤 👿",
    "facepalm": "🤦 🤦‍♂ 🤦‍♀ 🙄 😒 🙈",
    "party": "🎉 🥳 🎂 🎊 🍾 🎁 🎄",
}


def _norm(e: str) -> str:
    return (e or "").replace("\ufe0f", "").strip()


EMOJI_TAGS = {_norm(e): tag for tag, es in _EMOJI_GROUPS.items() for e in es.split()}


def tag_for_emoji(emoji: str | None) -> str | None:
    return EMOJI_TAGS.get(_norm(emoji))


# ───────────────────────── для промпта и разбора ответа ─────────────────────────

_TAG_RE = re.compile(r"\[\[\s*sticker\s*:\s*([a-z_]+)\s*\]\]", re.I)


def available_tags() -> list[str]:
    with conn() as c:
        rows = c.execute("SELECT DISTINCT tag FROM stickers").fetchall()
    return [r["tag"] for r in rows if r["tag"] in TAGS]


def prompt_rules() -> str:
    """Добавляется к системному промпту. Если стикеров в БД нет — пусто, и модель про них не знает."""
    tags = available_tags()
    if not tags:
        return ""
    listing = "; ".join(f"{t} — {TAGS[t]}" for t in tags)
    return (
        "\n\nСТИКЕРЫ. Ты можешь иногда ответить стикером: допиши в самый конец ответа метку [[sticker:тег]]. "
        "Используй это редко (примерно в каждом 6–8 ответе) и только когда стикер реально передаёт эмоцию "
        "лучше слов. Не используй в серьёзных или тяжёлых разговорах (кроме тегов support/hug/sad, и то бережно). "
        "Не повторяй один и тот же тег подряд. Метка идёт ПОСЛЕ текста, текст пиши всегда. "
        f"Доступные теги: {listing}. "
        "Если человек сам прислал стикер, он приходит как [стикер ...] — реагируй на эмоцию, "
        "а не на слово «стикер»; можно ответить тем же."
    )


def split_tag(text: str) -> tuple[str, str | None]:
    """'ха, ну ты даёшь [[sticker:laugh]]' -> ('ха, ну ты даёшь', 'laugh'). Неизвестный тег отбрасывается."""
    text = text or ""
    found = _TAG_RE.findall(text)
    clean = _TAG_RE.sub("", text).strip()
    tag = found[-1].lower() if found else None
    if tag not in available_tags():
        tag = None
    return clean, tag


def describe_incoming(sticker) -> str:
    """Превращает присланный стикер в текст для истории и модели."""
    parts = ["стикер"]
    if sticker.emoji:
        parts.append(sticker.emoji)
    if sticker.set_name:
        parts.append(f"набор {sticker.set_name}")
    tag = tag_for_emoji(sticker.emoji)
    if tag:
        parts.append(f"по смыслу: {TAGS[tag]}")
    return "[" + " · ".join(parts) + "]"


# ───────────────────────── выбор и отправка ─────────────────────────

_since: dict[int, int] = {}  # user_id -> сколько ответов Кая прошло с последнего стикера


def _pick(tag: str):
    with conn() as c:
        rows = c.execute(
            "SELECT file_unique_id, file_id FROM stickers WHERE tag=? "
            "ORDER BY last_used IS NOT NULL, last_used ASC LIMIT 6",
            (tag,),
        ).fetchall()
        if not rows:
            return None
        st = random.choice(rows)
        c.execute(
            "UPDATE stickers SET uses=uses+1, last_used=? WHERE file_unique_id=?",
            (time.time(), st["file_unique_id"]),
        )
        return st["file_id"]


async def maybe_send(bot, user_id: int, tag: str | None, *, force: bool = False,
                     user_sent_sticker: bool = False) -> bool:
    """Вызывать после КАЖДОГО ответа Кая (tag может быть None) — так ведётся счётчик антиспама."""
    since = _since.get(user_id, 99)
    _since[user_id] = since + 1
    if not tag:
        return False
    need = 2 if user_sent_sticker else MIN_GAP  # на стикер человека отвечаем охотнее
    if not force and since < need:
        return False
    file_id = _pick(tag)
    if not file_id:
        return False
    try:
        await bot.send_sticker(user_id, file_id)
    except Exception:
        log.exception("send_sticker не удался")
        return False
    _since[user_id] = 0
    return True


# ───────────────────────── админ-команды ─────────────────────────

def _is_admin(message: Message) -> bool:
    return bool(message.from_user) and message.from_user.id in ADMIN_IDS


async def cmd_loadset(message: Message, command: CommandObject):
    """/loadset <имя_набора> — загрузить весь набор, теги проставятся по эмодзи стикеров."""
    if not _is_admin(message):
        return
    name = (command.args or "").strip().split("/")[-1]  # можно вставить и ссылку t.me/addstickers/имя
    if not name:
        await message.answer("Напиши так: /loadset имя_набора", parse_mode=None)
        return
    try:
        sset = await message.bot.get_sticker_set(name)
    except Exception as e:
        await message.answer(f"Не вышло достать набор: {e}", parse_mode=None)
        return
    added: dict[str, int] = {}
    skipped = 0
    with conn() as c:
        for st in sset.stickers:
            if getattr(st, "type", "regular") == "custom_emoji":
                skipped += 1
                continue
            tag = tag_for_emoji(st.emoji)
            if not tag:
                skipped += 1
                continue
            c.execute(
                "INSERT INTO stickers(file_unique_id, file_id, emoji, set_name, tag) VALUES(?,?,?,?,?) "
                "ON CONFLICT(file_unique_id) DO UPDATE SET file_id=excluded.file_id",
                (st.file_unique_id, st.file_id, st.emoji, sset.name, tag),
            )
            added[tag] = added.get(tag, 0) + 1
    summary = ", ".join(f"{t}: {n}" for t, n in sorted(added.items())) or "ничего"
    await message.answer(f"Набор «{sset.title}»: добавлено ({summary}), пропущено без тега: {skipped}", parse_mode=None)


async def cmd_addsticker(message: Message, command: CommandObject):
    """Ответь командой /addsticker <тег> на стикер, чтобы добавить его вручную (или сменить тег)."""
    if not _is_admin(message):
        return
    tag = (command.args or "").strip().lower()
    st = message.reply_to_message.sticker if message.reply_to_message else None
    if not st or tag not in TAGS:
        await message.answer("Ответь на стикер командой /addsticker тег. Теги: " + ", ".join(TAGS), parse_mode=None)
        return
    with conn() as c:
        c.execute(
            "INSERT INTO stickers(file_unique_id, file_id, emoji, set_name, tag) VALUES(?,?,?,?,?) "
            "ON CONFLICT(file_unique_id) DO UPDATE SET tag=excluded.tag, file_id=excluded.file_id",
            (st.file_unique_id, st.file_id, st.emoji, st.set_name, tag),
        )
    await message.answer(f"Ок, стикер {st.emoji or ''} теперь «{tag}»", parse_mode=None)


async def cmd_stickers(message: Message):
    """/stickers — сколько стикеров по тегам и каких тегов не хватает."""
    if not _is_admin(message):
        return
    with conn() as c:
        rows = c.execute("SELECT tag, COUNT(*) n FROM stickers GROUP BY tag").fetchall()
    have = {r["tag"]: r["n"] for r in rows}
    lines = [f"{t}: {have.get(t, 0)}" for t in TAGS]
    await message.answer("Стикеры по тегам:\n" + "\n".join(lines), parse_mode=None)


def register(dp):
    """Регистрировать СРАЗУ после создания dp, до твоих хендлеров (aiogram берёт первый подошедший)."""
    dp.message.register(cmd_loadset, Command("loadset"))
    dp.message.register(cmd_addsticker, Command("addsticker"))
    dp.message.register(cmd_stickers, Command("stickers"))
