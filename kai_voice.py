"""Голос Кая: единая точка, через которую Кай пишет сам (напоминания, «куда пропал»)
и через которую можно отправлять обычные ответы (typing-пауза + сохранение в историю + стикер).

Для интеграции нужны две твои функции из main.py:
    build_system_prompt(user_id) -> str     (системный промпт с вайбом и about; sync или async)
    save_message(user_id, role, content)    (запись в таблицу messages; sync или async)
"""
import asyncio
import inspect
import logging

from kai_db import conn

log = logging.getLogger("kai.voice")


async def _maybe_await(x):
    return await x if inspect.isawaitable(x) else x


class Voice:
    def __init__(self, bot, client, model, build_system_prompt, save_message, history_limit=14):
        self.bot = bot
        self.client = client
        self.model = model
        self.build_system_prompt = build_system_prompt
        self.save_message = save_message
        self.history_limit = history_limit

    def history(self, user_id: int, limit: int | None = None) -> list[dict]:
        with conn() as c:
            rows = c.execute(
                "SELECT role, content FROM messages WHERE user_id=? ORDER BY rowid DESC LIMIT ?",
                (user_id, limit or self.history_limit),
            ).fetchall()
        return [
            {"role": "user" if r["role"] == "user" else "assistant", "content": r["content"]}
            for r in reversed(rows)
            if r["content"]
        ]

    async def say(self, user_id: int, task: str, *, stickers: bool = False,
                  temperature: float = 0.9, max_tokens: int = 220) -> str:
        """Кай сам формулирует сообщение по служебной задаче `task` (человек её не видит)."""
        system = await _maybe_await(self.build_system_prompt(user_id))
        if stickers:
            import kai_stickers
            system += kai_stickers.prompt_rules()
        messages = [
            {"role": "system", "content": system},
            *self.history(user_id),
            {"role": "system", "content": "[Служебная задача, не упоминай её вслух]: " + task},
        ]
        r = await self.client.chat.completions.create(
            model=self.model, messages=messages, temperature=temperature, max_tokens=max_tokens
        )
        return (r.choices[0].message.content or "").strip()

    async def send(self, user_id: int, text: str, sticker_tag: str | None = None, *,
                   force_sticker: bool = False, user_sent_sticker: bool = False):
        """Печатает «typing», отправляет текст, сохраняет в историю, при необходимости шлёт стикер.
        Вызывай после КАЖДОГО ответа (даже с sticker_tag=None): так работает счётчик антиспама стикеров."""
        import kai_stickers
        text = (text or "").strip()
        if text:
            try:
                await self.bot.send_chat_action(user_id, "typing")
            except Exception:
                pass
            await asyncio.sleep(min(0.6 + len(text) * 0.03, 4.0))
            await self.bot.send_message(user_id, text, parse_mode=None)
            await _maybe_await(self.save_message(user_id, "assistant", text))
        await kai_stickers.maybe_send(
            self.bot, user_id, sticker_tag, force=force_sticker, user_sent_sticker=user_sent_sticker
        )
