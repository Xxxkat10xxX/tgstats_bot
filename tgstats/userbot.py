"""Userbot на Telethon (обычный аккаунт Telegram).

Зачем он нужен: Bot API не сообщает ботам об удалении сообщений в группах.
Userbot, состоящий в тех же чатах, получает эти события и отмечает сообщения
удалёнными в общей базе, а бот пересылает их в LOG_CHAT_ID. Также userbot
умеет выгрузить всю старую историю чата (импорт).

Работают только супергруппы (у обычных маленьких групп Telegram не передаёт
ID чата в событии удаления, а номера сообщений у бота и аккаунта различаются).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from telethon import TelegramClient, events, utils
from telethon.tl import types as tl

from .config import Config
from .db import Database, MessageRecord, UserRecord
from .notify import notify_deleted

log = logging.getLogger(__name__)


# ============================================================================ conversion
def tl_content_type(msg: Any) -> str:
    checks = (
        ("sticker", "sticker"), ("gif", "animation"), ("video_note", "video_note"),
        ("voice", "voice"), ("video", "video"), ("audio", "audio"), ("photo", "photo"),
        ("poll", "poll"), ("dice", "dice"), ("venue", "venue"), ("geo", "location"),
        ("contact", "contact"), ("game", "game"), ("document", "document"),
    )
    for attr, name in checks:
        if getattr(msg, attr, None):
            return name
    if msg.media is None or isinstance(msg.media, tl.MessageMediaWebPage):
        return "text"
    return "other"


def _text_of(value: Any) -> str:
    return getattr(value, "text", value) if value is not None else ""


def tl_text(msg: Any, ctype: str) -> str | None:
    if msg.message:
        return msg.message
    if ctype == "sticker" and msg.file is not None:
        return msg.file.emoji
    if ctype == "poll" and msg.poll is not None:
        poll = msg.poll.poll
        options = "; ".join(_text_of(a.text) for a in poll.answers)
        return f"{_text_of(poll.question)} [{options}]"
    if ctype == "dice" and msg.dice is not None:
        return f"{msg.dice.emoticon} {msg.dice.value}"
    return None


def tl_reply_to(msg: Any) -> int | None:
    r = msg.reply_to
    if not isinstance(r, tl.MessageReplyHeader) or not r.reply_to_msg_id:
        return None
    # в форуме без явного ответа reply_to_msg_id указывает на корень темы
    if getattr(r, "forum_topic", False) and not r.reply_to_top_id:
        return None
    return r.reply_to_msg_id


def tl_thread(msg: Any) -> int | None:
    r = msg.reply_to
    if isinstance(r, tl.MessageReplyHeader) and getattr(r, "forum_topic", False):
        return r.reply_to_top_id or r.reply_to_msg_id
    return None


def tl_record(msg: Any, chat_id: int, source: str = "userbot") -> MessageRecord:
    ctype = tl_content_type(msg)
    return MessageRecord(
        chat_id=chat_id,
        message_id=msg.id,
        user_id=msg.sender_id,
        date=int(msg.date.timestamp()),
        text=tl_text(msg, ctype),
        content_type=ctype,
        reply_to=tl_reply_to(msg),
        thread_id=tl_thread(msg),
        is_forward=msg.fwd_from is not None,
        media_group=str(msg.grouped_id) if msg.grouped_id else None,
        edited_at=int(msg.edit_date.timestamp()) if msg.edit_date else None,
        source=source,
    )


def tl_user(entity: Any) -> UserRecord | None:
    if entity is None:
        return None
    if isinstance(entity, tl.User):
        return UserRecord(entity.id, entity.username, entity.first_name, entity.last_name, bool(entity.bot))
    if isinstance(entity, (tl.Channel, tl.Chat)):
        return UserRecord(utils.get_peer_id(entity), getattr(entity, "username", None), entity.title)
    return None


def chat_type(entity: Any) -> str:
    if isinstance(entity, tl.Channel):
        return "supergroup" if entity.megagroup or entity.gigagroup else "channel"
    if isinstance(entity, tl.Chat):
        return "group"
    return "private"


# ============================================================================ client
def make_client(cfg: Config) -> TelegramClient:
    if not cfg.userbot_enabled:
        raise SystemExit("Для userbot задайте API_ID и API_HASH в .env (https://my.telegram.org)")
    return TelegramClient(str(cfg.session_path), cfg.api_id, cfg.api_hash)


async def login(cfg: Config) -> None:
    client = make_client(cfg)
    await client.start()  # интерактивно спросит телефон, код и пароль 2FA
    me = await client.get_me()
    print(f"✅ Вход выполнен: {me.first_name} (@{me.username}), id {me.id}")
    print(f"Сессия сохранена в {cfg.session_path}.session")
    await client.disconnect()


async def list_chats(cfg: Config) -> None:
    client = make_client(cfg)
    await client.start()
    print(f"{'ID':>16}  {'тип':<11} название")
    async for d in client.iter_dialogs():
        if d.is_group:
            print(f"{d.id:>16}  {chat_type(d.entity):<11} {d.name}")
    await client.disconnect()


async def _resolve_chat(client: TelegramClient, ref: str):
    await client.get_dialogs()  # наполнить кэш сущностей
    try:
        return await client.get_entity(int(ref))
    except ValueError:
        return await client.get_entity(ref)


async def import_history(cfg: Config, ref: str, limit: int | None = None) -> None:
    """Выгрузить историю чата через аккаунт пользователя."""
    db = Database(cfg.db_path)
    client = make_client(cfg)
    await client.start()
    entity = await _resolve_chat(client, ref)
    chat_id = utils.get_peer_id(entity)
    db.upsert_chat(chat_id, getattr(entity, "title", None), chat_type(entity))
    print(f"Импорт истории «{getattr(entity, 'title', chat_id)}» ({chat_id})…")
    batch: list[MessageRecord] = []
    users: dict[int, UserRecord] = {}
    total = 0
    events_batch: list[tuple[int, str, int]] = []
    async for msg in client.iter_messages(entity, limit=limit, reverse=True):
        if isinstance(msg, tl.MessageService):
            a, date = msg.action, int(msg.date.timestamp())
            if isinstance(a, tl.MessageActionChatAddUser):
                events_batch += [(uid, "join", date) for uid in a.users]
            elif isinstance(a, tl.MessageActionChatJoinedByLink | tl.MessageActionChatJoinedByRequest):
                if msg.sender_id:
                    events_batch.append((msg.sender_id, "join", date))
            elif isinstance(a, tl.MessageActionChatDeleteUser):
                events_batch.append((a.user_id, "leave" if a.user_id == msg.sender_id else "kick", date))
            continue
        u = tl_user(msg.sender)
        if u:
            users[u.user_id] = u
        batch.append(tl_record(msg, chat_id, "import"))
        if len(batch) >= 1000:
            db.upsert_users(users.values())
            total += db.save_messages(batch)
            users.clear()
            batch.clear()
            print(f"  … {total} сообщений", flush=True)
    db.upsert_users(users.values())
    total += db.save_messages(batch)
    for uid, ev, date in events_batch:
        db.add_member_event(chat_id, uid, ev, date)
    print(f"✅ Готово: добавлено {total} сообщений, событий участников: {len(events_batch)}")
    await client.disconnect()
    db.close()


async def run_userbot(cfg: Config) -> None:
    """Постоянная работа: следим за новыми/изменёнными/удалёнными сообщениями."""
    db = Database(cfg.db_path)
    client = make_client(cfg)
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Userbot не авторизован. Выполните: python -m tgstats userbot-login")
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) \
        if cfg.bot_token and cfg.log_chat_id else None
    me = await client.get_me()
    log.info("Userbot %s (id %s) запущен", me.first_name, me.id)

    def tracked(chat_id: int | None) -> bool:
        if chat_id is None or chat_id > 0:
            return False
        return cfg.chat_allowed(chat_id)

    async def download(msg: Any, chat_id: int) -> None:
        if not msg.file or (msg.file.size or 0) > cfg.media_max_mb * 1024 * 1024:
            return
        folder = cfg.media_dir / str(chat_id)
        folder.mkdir(parents=True, exist_ok=True)
        try:
            path = await msg.download_media(file=str(folder / str(msg.id)))
            if path:
                await db.run(db.set_file_path, chat_id, msg.id, str(path))
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось скачать медиа: %s", e)

    @client.on(events.NewMessage())
    async def on_new(event: events.NewMessage.Event) -> None:
        if not event.is_group or not tracked(event.chat_id):
            return
        msg = event.message
        u = tl_user(msg.sender)
        if u:
            await db.run(db.upsert_users, [u])
        await db.run(db.save_message, tl_record(msg, event.chat_id))
        if cfg.save_media and msg.media and not isinstance(msg.media, tl.MessageMediaWebPage):
            existing = await db.run(db.query_one, "SELECT file_path FROM messages WHERE chat_id=? AND message_id=?",
                                    (event.chat_id, msg.id))
            if not existing or not existing["file_path"]:
                asyncio.create_task(download(msg, event.chat_id))

    @client.on(events.MessageEdited())
    async def on_edit(event: events.MessageEdited.Event) -> None:
        if not event.is_group or not tracked(event.chat_id):
            return
        msg = event.message
        if msg.edit_date is None:
            return  # изменение реакций/просмотров, а не текста
        await db.run(db.register_edit, tl_record(msg, event.chat_id), int(msg.edit_date.timestamp()))

    @client.on(events.MessageDeleted())
    async def on_deleted(event: events.MessageDeleted.Event) -> None:
        chat_id = event.chat_id
        if not tracked(chat_id):
            return
        rows = await db.run(db.mark_deleted, chat_id, event.deleted_ids)
        log.info("Удалено в %s: %s (в базе найдено %d)", chat_id, event.deleted_ids, len(rows))
        if rows and bot is not None:
            title = await db.run(db.chat_title, chat_id)
            await notify_deleted(bot, cfg.log_chat_id, title, rows, cfg.tz)

    try:
        await client.run_until_disconnected()
    finally:
        if bot is not None:
            await bot.session.close()
        db.close()
