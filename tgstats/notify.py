"""Пересылка удалённых/изменённых сообщений в лог-чат или владельцу.

Используется и ботом, и userbot'ом (через Bot API с тем же токеном)."""
from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile

from .textutils import display_name, esc, truncate

log = logging.getLogger(__name__)

SEND_WITH_CAPTION = {
    "photo": ("send_photo", "photo"),
    "video": ("send_video", "video"),
    "animation": ("send_animation", "animation"),
    "voice": ("send_voice", "voice"),
    "audio": ("send_audio", "audio"),
    "document": ("send_document", "document"),
}
SEND_NO_CAPTION = {
    "sticker": ("send_sticker", "sticker"),
    "video_note": ("send_video_note", "video_note"),
}


def _fmt(ts: int | None, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%d.%m.%Y %H:%M:%S") if ts else "?"


def deleted_header(row: Mapping, chat_title: str, tz: ZoneInfo) -> str:
    return (
        f"🗑 <b>Удалено</b> в «{esc(chat_title)}»\n"
        f"👤 {display_name(row, link=True)}"
        + (f" (@{esc(row['username'])})" if row["username"] else "")
        + f"\n🕐 Отправлено: {_fmt(row['date'], tz)}"
        + (f"\n✏️ Редактировалось: {row['edit_count']} раз" if row["edit_count"] else "")
    )


async def send_message_copy(bot: Bot, target: int, row: Mapping, header: str) -> None:
    """Отправить сохранённое сообщение (текст + медиа, если есть)."""
    text = row["text"] or ""
    ctype = row["content_type"]
    media = None
    file_path = row["file_path"]
    if file_path and os.path.exists(file_path):
        media = FSInputFile(file_path)
    elif row["file_id"]:
        media = row["file_id"]

    if media is not None and ctype in SEND_WITH_CAPTION:
        method, arg = SEND_WITH_CAPTION[ctype]
        caption = header + ("\n\n" + esc(truncate(text, 1024 - len(header) - 10)) if text else "")
        try:
            await getattr(bot, method)(target, **{arg: media}, caption=caption[:1024], parse_mode="HTML")
            return
        except TelegramAPIError as e:
            log.warning("Не удалось переслать медиа %s: %s", ctype, e)
    elif media is not None and ctype in SEND_NO_CAPTION:
        method, arg = SEND_NO_CAPTION[ctype]
        try:
            await bot.send_message(target, header, parse_mode="HTML")
            await getattr(bot, method)(target, **{arg: media})
            return
        except TelegramAPIError as e:
            log.warning("Не удалось переслать медиа %s: %s", ctype, e)

    body = header
    if ctype != "text":
        body += f"\n📎 Тип: {ctype}" + (" (файл недоступен)" if media is None and ctype not in ("poll", "dice", "location", "venue", "contact") else "")
    if text:
        body += "\n\n" + esc(truncate(text, 3800))
    await bot.send_message(target, body, parse_mode="HTML", disable_web_page_preview=True)


async def notify_deleted(bot: Bot, target: int, chat_title: str, rows: Iterable[Mapping], tz: ZoneInfo) -> None:
    for row in rows:
        try:
            await send_message_copy(bot, target, row, deleted_header(row, chat_title, tz))
        except TelegramAPIError as e:
            log.warning("Не удалось отправить уведомление об удалении в %s: %s", target, e)


async def notify_edited(bot: Bot, target: int, chat_title: str, author: str, old: str | None,
                        new: str | None) -> None:
    text = (
        f"✏️ <b>Изменено</b> в «{esc(chat_title)}»\n👤 {author}\n\n"
        f"<b>Было:</b>\n{esc(truncate(old, 1800))}\n\n<b>Стало:</b>\n{esc(truncate(new, 1800))}"
    )
    try:
        await bot.send_message(target, text, parse_mode="HTML", disable_web_page_preview=True)
    except TelegramAPIError as e:
        log.warning("Не удалось отправить уведомление об изменении: %s", e)
