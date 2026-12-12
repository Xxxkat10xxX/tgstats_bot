"""Telegram-бот: собирает историю чата и отвечает на команды статистики."""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand, BufferedInputFile, BusinessConnection, BusinessMessagesDeleted,
    ChatMemberUpdated, Message, MessageReactionUpdated, ReactionTypeCustomEmoji,
    ReactionTypeEmoji,
)

from . import charts, stats
from .config import Config
from .convert import (
    edit_ts, file_info, is_service, to_record, user_record, users_from_message,
)
from .db import Database
from .watcher import Watcher, pseudo_user_id
from .notify import notify_deleted, notify_edited, send_message_copy, deleted_header
from .textutils import display_name, esc, parse_period, truncate

log = logging.getLogger(__name__)

GROUP_TYPES = {"group", "supergroup"}
HELP = """<b>📊 Бот статистики чата</b>

Добавьте меня в группу и <b>сделайте администратором</b> — тогда я вижу все сообщения \
и реакции. Старую историю я загружаю сам, а удалённые сообщения сохраняю — для этого \
нужен служебный канал: создайте приватный канал и добавьте меня туда администратором.

<b>Статистика</b> (период необязателен: <code>24h</code>, <code>7d</code>, <code>4w</code>, \
<code>3m</code>, <code>1y</code>, <code>today</code>, <code>week</code>, <code>month</code>, <code>all</code>):
/stats [период] — общая сводка
/top [метрика] [период] — рейтинг участников \
(messages, words, chars, media, stickers, voice, replies, forwards, avglen, edits, deleted)
/me — моя статистика
/user @ник | ответом — статистика участника
/hours [период] — активность по часам и дням недели
/words [период] [@ник] — популярные слова
/emoji [период] — популярные эмодзи
/links [период] — сайты, хэштеги, упоминания
/media [период] — типы сообщений
/replies [период] — кто с кем общается, самые обсуждаемые сообщения
/reactions [период] — реакции
/records [период] — рекорды чата
/silence — кто дольше всех молчит
/members [период] — пришедшие и ушедшие
/chart [days|hours|heat|users] [период] — график

<b>Для администраторов</b> (результат приходит в личку):
/deleted [N] [@ник] — последние удалённые сообщения
/edits [N] [@ник] — история изменений
/export — выгрузка сообщений в CSV

/status — загрузка истории и отслеживание удалений
/rescan — загрузить историю заново (админы)
/id — показать ID чата и ваш ID"""

COMMANDS = [
    BotCommand(command="stats", description="Общая статистика чата"),
    BotCommand(command="top", description="Рейтинг участников"),
    BotCommand(command="me", description="Моя статистика"),
    BotCommand(command="user", description="Статистика участника"),
    BotCommand(command="hours", description="Активность по часам"),
    BotCommand(command="words", description="Популярные слова"),
    BotCommand(command="emoji", description="Популярные эмодзи"),
    BotCommand(command="links", description="Ссылки, хэштеги, упоминания"),
    BotCommand(command="media", description="Типы сообщений"),
    BotCommand(command="replies", description="Кто с кем общается"),
    BotCommand(command="reactions", description="Реакции"),
    BotCommand(command="records", description="Рекорды чата"),
    BotCommand(command="silence", description="Кто дольше всех молчит"),
    BotCommand(command="members", description="Пришедшие и ушедшие"),
    BotCommand(command="chart", description="График активности"),
    BotCommand(command="deleted", description="Удалённые сообщения (админы)"),
    BotCommand(command="edits", description="История изменений (админы)"),
    BotCommand(command="status", description="Загрузка истории и удаления"),
    BotCommand(command="help", description="Справка"),
]


# ============================================================================ helpers
def split_text(text: str, limit: int = 4000) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur:
        chunks.append(cur)
    return chunks


async def answer_long(message: Message, text: str) -> None:
    for chunk in split_text(text):
        await message.answer(chunk, disable_web_page_preview=True)


async def is_admin(bot: Bot, cfg: Config, chat_id: int, user_id: int) -> bool:
    if user_id in cfg.admin_ids:
        return True
    try:
        member = await bot.get_chat_member(chat_id, user_id)
    except TelegramAPIError:
        return False
    return member.status in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR)


class Args:
    """Разбор аргументов команды: период, @пользователь, число, прочие слова."""

    def __init__(self, command: CommandObject | None):
        self.tokens = (command.args or "").split() if command else []
        self.since: int | None = None
        self.label = "за всё время"
        self.username: str | None = None
        self.number: int | None = None
        self.chat_id: int | None = None
        self.user_id: int | None = None
        self.words: list[str] = []
        for t in self.tokens:
            period = parse_period(t)
            if period is not None:
                self.since, self.label = period
            elif t.startswith("@"):
                self.username = t
            elif t.lstrip("-").isdigit():
                n = int(t)
                if n < 0:
                    self.chat_id = n
                elif n <= 1000:
                    self.number = n
                else:
                    self.user_id = n
            else:
                self.words.append(t.lower())


_cooldown: dict[tuple[int, str], float] = {}


def on_cooldown(chat_id: int, name: str, seconds: float = 3) -> bool:
    now = time.monotonic()
    key = (chat_id, name)
    if now - _cooldown.get(key, 0) < seconds:
        return True
    _cooldown[key] = now
    return False


# ============================================================================ collecting
def build_collector(cfg: Config, db: Database, watcher: Watcher):
    known_chats: set[int] = set()
    known_users: set[int] = set()

    async def download_media(bot: Bot, message: Message) -> None:
        file_id, size, ext = file_info(message)
        if not file_id or (size and size > cfg.media_max_mb * 1024 * 1024):
            return
        folder = cfg.media_dir / str(message.chat.id)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{message.message_id}{ext}"
        try:
            await bot.download(file_id, destination=path)
            await db.run(db.set_file_path, message.chat.id, message.message_id, str(path))
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось скачать медиа %s/%s: %s", message.chat.id, message.message_id, e)

    async def store(message: Message, bot: Bot, source: str = "bot") -> None:
        chat = message.chat
        if chat.id not in known_chats:
            await db.run(db.upsert_chat, chat.id, chat.title or chat.full_name,
                         "business" if source == "business" else chat.type)
            known_chats.add(chat.id)
        await db.run(db.upsert_users, users_from_message(message))
        date = int(message.date.timestamp())
        user = message.from_user
        if user and user.id not in known_users:
            known_users.add(user.id)
            # автор мог попасть в базу из старой истории только по имени (скрытая пересылка)
            await db.run(db.merge_user, pseudo_user_id(user.full_name), user.id)
        if chat.type == "supergroup" and source == "bot" and cfg.history_scan:
            if await db.run(db.ensure_scan, chat.id, message.message_id):
                log.info("Чат %s: запланирована загрузка истории до сообщения %s", chat.id, message.message_id)
                watcher.wake()

        if message.migrate_to_chat_id:
            log.info("Чат %s мигрировал в %s", chat.id, message.migrate_to_chat_id)
            await db.run(db.migrate_chat, chat.id, message.migrate_to_chat_id)
            return
        if message.new_chat_members:
            for u in message.new_chat_members:
                await db.run(db.add_member_event, chat.id, u.id, "join", date)
            return
        if message.left_chat_member:
            u = message.left_chat_member
            event = "leave" if message.from_user and message.from_user.id == u.id else "kick"
            await db.run(db.add_member_event, chat.id, u.id, event, date)
            return
        if is_service(message):
            return
        if message.text and message.text.startswith("/"):
            return  # команды ботам в статистику не идут
        await db.run(db.save_message, to_record(message, source))
        if cfg.save_media and message.content_type != "text":
            asyncio.create_task(download_media(bot, message))

    return store


# ============================================================================ router
def build_router(cfg: Config, db: Database, watcher: Watcher | None = None) -> Router:
    router = Router()
    watcher = watcher or Watcher(cfg, db)
    store = build_collector(cfg, db, watcher)

    # ---------------------------------------------------------------- сбор (middleware)
    @router.message.outer_middleware()
    async def collect(handler: Callable[[Message, dict], Awaitable[Any]], event: Message,
                      data: dict[str, Any]) -> Any:
        if event.chat.type in GROUP_TYPES:
            if not cfg.chat_allowed(event.chat.id):
                return None
            try:
                await store(event, data["bot"])
            except Exception:  # noqa: BLE001
                log.exception("Ошибка сохранения сообщения")
        return await handler(event, data)

    @router.edited_message(F.chat.type.in_(GROUP_TYPES))
    async def on_edit(message: Message, bot: Bot) -> None:
        if not cfg.chat_allowed(message.chat.id):
            return
        record = to_record(message)
        edit_date = edit_ts(message)
        await db.run(db.upsert_users, users_from_message(message))
        old = await db.run(db.register_edit, record, edit_date)
        if cfg.log_edits and cfg.log_chat_id and old is not None and old != record.text:
            author = display_name(
                {"first_name": message.from_user.first_name if message.from_user else None,
                 "last_name": message.from_user.last_name if message.from_user else None,
                 "username": message.from_user.username if message.from_user else None},
                record.user_id, link=True)
            await notify_edited(bot, cfg.log_chat_id, message.chat.title or str(message.chat.id),
                                author, old, record.text)

    @router.message_reaction()
    async def on_reaction(event: MessageReactionUpdated) -> None:
        if not cfg.chat_allowed(event.chat.id):
            return
        actor = event.user.id if event.user else (event.actor_chat.id if event.actor_chat else None)
        if actor is None:
            return
        if event.user:
            await db.run(db.upsert_users, [user_record(event.user)])
        emojis = []
        for r in event.new_reaction:
            if isinstance(r, ReactionTypeEmoji):
                emojis.append(r.emoji)
            elif isinstance(r, ReactionTypeCustomEmoji):
                emojis.append("🌀")  # кастомные эмодзи считаем одним значком
            else:
                emojis.append("⭐️")
        await db.run(db.set_reactions, event.chat.id, event.message_id, actor, emojis,
                     int(event.date.timestamp()))

    @router.my_chat_member()
    async def on_my_member(event: ChatMemberUpdated, bot: Bot) -> None:
        chat = event.chat
        if chat.type == "channel":
            await on_storage_channel(event, bot)
            return
        if chat.type not in GROUP_TYPES:
            return
        status = event.new_chat_member.status
        if status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
            return
        if not cfg.chat_allowed(chat.id):
            log.info("Чат %s не в ALLOWED_CHATS — выхожу", chat.id)
            try:
                await bot.send_message(chat.id, "Этот бот работает только в разрешённых чатах.")
                await bot.leave_chat(chat.id)
            except TelegramAPIError:
                pass
            return
        await db.run(db.upsert_chat, chat.id, chat.title, chat.type)
        old = event.old_chat_member.status
        if old in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
            lines = ["👋 Привет! Я считаю статистику этого чата и сохраняю изменённые и удалённые сообщения."]
            if status != ChatMemberStatus.ADMINISTRATOR:
                lines.append("<b>Сделайте меня администратором</b>, чтобы я видел все сообщения и реакции.")
            full = None
            try:
                full = await bot.get_chat(chat.id)
            except TelegramAPIError:
                pass
            if full is not None and full.has_protected_content:
                lines.append("⚠️ В группе запрещено копирование контента — загрузить старую историю "
                             "и отслеживать удаления я не смогу. Снимите запрет в настройках группы.")
            elif chat.type != "supergroup":
                lines.append("ℹ️ Это обычная группа: старую историю загрузить нельзя, считаю с этого момента.")
            elif not cfg.history_scan:
                pass
            elif watcher.storage_id():
                lines.append("⏳ Начинаю загружать историю чата — по готовности пришлю итоги. Прогресс: /status")
            else:
                lines.append("⏳ Чтобы загрузить старую историю и ловить удалённые сообщения, мне нужен "
                             "служебный канал: создайте приватный канал и добавьте меня туда администратором.")
            lines.append("Команды — /help")
            sent = await bot.send_message(chat.id, "\n".join(lines))
            if chat.type == "supergroup" and cfg.history_scan:
                await db.run(db.ensure_scan, chat.id, sent.message_id - 1)
                watcher.wake()
        elif status == ChatMemberStatus.ADMINISTRATOR and old != ChatMemberStatus.ADMINISTRATOR:
            await bot.send_message(chat.id, "✅ Теперь я администратор и вижу всё. Команды — /help")

    async def on_storage_channel(event: ChatMemberUpdated, bot: Bot) -> None:
        """Бота добавили в канал — делаем его служебным хранилищем."""
        chat = event.chat
        status = event.new_chat_member.status
        current = watcher.storage_id()
        if status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
            if current == chat.id and not cfg.storage_chat_id:
                watcher.set_storage(None)
                log.warning("Бота удалили из канала-хранилища %s", chat.id)
            return
        if status != ChatMemberStatus.ADMINISTRATOR or current == chat.id:
            return
        adder = event.from_user.id if event.from_user else 0
        allowed = adder in cfg.admin_ids if cfg.admin_ids else current is None
        if cfg.storage_chat_id or not allowed:
            log.info("Отказ подключить канал %s как хранилище (добавил %s)", chat.id, adder)
            try:
                await bot.leave_chat(chat.id)
            except TelegramAPIError:
                pass
            return
        rights = event.new_chat_member
        if not (getattr(rights, "can_post_messages", True) and getattr(rights, "can_delete_messages", True)):
            await bot.send_message(chat.id, "⚠️ Дайте мне права публиковать и удалять сообщения.")
        watcher.set_storage(chat.id)
        log.info("Канал %s подключён как хранилище", chat.id)
        await bot.send_message(
            chat.id,
            "✅ Этот канал подключён как служебное хранилище.\n"
            "Через него я загружаю историю групп и проверяю, какие сообщения удалены "
            "(временные копии сразу стираются). Сюда же буду присылать удалённые сообщения. "
            "Не удаляйте меня отсюда.",
        )

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        if message.chat.type not in GROUP_TYPES:
            storage = watcher.storage_id()
            await message.answer(f"Служебный канал: {'<code>' + str(storage) + '</code>' if storage else 'не подключён'}")
            return
        chat_id = message.chat.id
        scan = await db.run(db.get_scan, chat_id)
        storage = watcher.storage_id()
        total = await db.run(db.query_one, "SELECT COUNT(*) n, SUM(deleted_at IS NOT NULL) d FROM messages WHERE chat_id=?", (chat_id,))
        lines = ["⚙️ <b>Состояние</b>", "",
                 f"💾 В базе сообщений: <b>{total['n']}</b>, из них удалённых: <b>{total['d'] or 0}</b>"]
        if not storage:
            lines.append("📦 Служебный канал не подключён — история не загружается, удаления не отслеживаются. "
                         "Создайте приватный канал и добавьте меня туда администратором.")
        elif watcher.storage_problem:
            lines.append(f"📦 ⚠️ Проблема с каналом-хранилищем: {esc(watcher.storage_problem)}")
        else:
            lines.append(f"📦 Служебный канал подключён · проверка удалений: "
                         f"{'включена' if cfg.delete_check else 'выключена'} "
                         f"(сообщения за {cfg.delete_check_days} дн.)")
        if scan is None:
            lines.append("📜 Загрузка истории: не запускалась")
        elif scan["status"] == "pending":
            done = scan["max_id"] - scan["next_id"]
            p = done / scan["max_id"] * 100 if scan["max_id"] else 100
            lines.append(f"📜 Загрузка истории: <b>{p:.0f}%</b> (найдено {scan['found']}, "
                         f"скорость ~{watcher.throttle.rate:.1f} сообщ./с)")
        elif scan["status"] == "done":
            lines.append(f"📜 История загружена: {scan['found']} сообщений")
        else:
            lines.append(f"📜 Загрузка истории остановлена: {esc(scan['error'] or '')}")
        await message.answer("\n".join(lines))

    @router.message(Command("rescan"))
    async def cmd_rescan(message: Message) -> None:
        if message.chat.type != "supergroup":
            await message.answer("Загрузка истории работает только в супергруппах.")
            return
        if not await is_admin(message.bot, cfg, message.chat.id, message.from_user.id):
            await message.answer("⛔️ Команда только для администраторов чата.")
            return
        await db.run(db.execute, "DELETE FROM history_scans WHERE chat_id=?", (message.chat.id,))
        await db.run(db.ensure_scan, message.chat.id, message.message_id)
        watcher.wake()
        await message.answer("🔄 Загружаю историю заново (уже сохранённые сообщения пропускаю). Прогресс: /status")

    # ---------------------------------------------------------------- business
    @router.business_connection()
    async def on_business_connection(conn: BusinessConnection, bot: Bot) -> None:
        await db.run(db.save_business_connection, conn.id, conn.user.id, conn.user_chat_id, conn.is_enabled)
        if conn.is_enabled:
            try:
                await bot.send_message(
                    conn.user_chat_id,
                    "✅ Бот подключён к вашему бизнес-аккаунту. Буду присылать сюда удалённые "
                    "собеседниками сообщения из ваших личных чатов.",
                )
            except TelegramAPIError:
                pass

    @router.business_message()
    async def on_business_message(message: Message, bot: Bot) -> None:
        await store(message, bot, source="business")

    @router.edited_business_message()
    async def on_business_edit(message: Message) -> None:
        record = to_record(message, "business")
        await db.run(db.register_edit, record, edit_ts(message))

    @router.deleted_business_messages()
    async def on_business_deleted(event: BusinessMessagesDeleted, bot: Bot) -> None:
        rows = await db.run(db.mark_deleted, event.chat.id, event.message_ids)
        target = await db.run(db.business_owner_chat, event.business_connection_id)
        if target is None:
            try:
                conn = await bot.get_business_connection(event.business_connection_id)
                target = conn.user_chat_id
                await db.run(db.save_business_connection, conn.id, conn.user.id,
                             conn.user_chat_id, conn.is_enabled)
            except TelegramAPIError:
                return
        title = event.chat.full_name or str(event.chat.id)
        await notify_deleted(bot, target, title, rows, cfg.tz)

    # ---------------------------------------------------------------- общие команды
    @router.message(CommandStart())
    @router.message(Command("help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(HELP)

    @router.message(Command("id"))
    async def cmd_id(message: Message) -> None:
        uid = message.from_user.id if message.from_user else None
        text = f"👤 Ваш ID: <code>{uid}</code>"
        if message.chat.type != "private":
            text += f"\n💬 ID чата: <code>{message.chat.id}</code>"
        await message.answer(text)

    # ---------------------------------------------------------------- статистика
    async def group_only(message: Message) -> bool:
        if message.chat.type not in GROUP_TYPES:
            await message.answer("Эта команда работает в группе. Добавьте меня в чат и вызовите её там.")
            return False
        if on_cooldown(message.chat.id, (message.text or "").split()[0]):
            return False
        return True

    def stat_command(name: str, func: Callable[[Message, Args], Any]):
        @router.message(Command(name))
        async def handler(message: Message, command: CommandObject) -> None:
            if not await group_only(message):
                return
            args = Args(command)
            await message.bot.send_chat_action(message.chat.id, "typing")
            text = await func(message, args)
            if text:
                await answer_long(message, text)
        handler.__name__ = f"cmd_{name}"
        return handler

    async def resolve_user(message: Message, args: Args) -> int | None:
        reply = message.reply_to_message
        if reply and not (reply.from_user and reply.from_user.is_bot and reply.from_user.id == message.bot.id):
            if reply.sender_chat:
                return reply.sender_chat.id
            if reply.from_user:
                return reply.from_user.id
        if args.username:
            return await db.run(db.find_user, message.chat.id, args.username)
        return args.user_id

    tz = cfg.tz
    cid = lambda m: m.chat.id  # noqa: E731

    async def _stats(m, a):
        return await db.run(stats.overview, db, cid(m), a.since, a.label, tz)

    async def _top(m, a):
        metric = a.words[0] if a.words else "messages"
        return await db.run(stats.top_users, db, cid(m), a.since, a.label, metric)

    async def _me(m, a):
        uid = m.sender_chat.id if m.sender_chat else m.from_user.id
        return await db.run(stats.user_profile, db, cid(m), uid, tz)

    async def _user(m, a):
        uid = await resolve_user(m, a)
        if uid is None:
            return "Укажите участника: ответьте командой на его сообщение или напишите /user @ник"
        return await db.run(stats.user_profile, db, cid(m), uid, tz)

    async def _hours(m, a):
        return await db.run(stats.hours_report, db, cid(m), a.since, a.label, tz)

    async def _words(m, a):
        uid = await resolve_user(m, a) if (a.username or a.user_id or m.reply_to_message) else None
        label = a.label
        return await db.run(stats.words_report, db, cid(m), a.since, label, uid)

    async def _emoji(m, a):
        return await db.run(stats.emoji_report, db, cid(m), a.since, a.label)

    async def _links(m, a):
        return await db.run(stats.links_report, db, cid(m), a.since, a.label)

    async def _media(m, a):
        return await db.run(stats.media_report, db, cid(m), a.since, a.label)

    async def _replies(m, a):
        return await db.run(stats.replies_report, db, cid(m), a.since, a.label, tz)

    async def _reactions(m, a):
        return await db.run(stats.reactions_report, db, cid(m), a.since, a.label)

    async def _records(m, a):
        return await db.run(stats.records_report, db, cid(m), a.since, a.label, tz)

    async def _silence(m, a):
        return await db.run(stats.silence_report, db, cid(m), tz)

    async def _members(m, a):
        return await db.run(stats.members_report, db, cid(m), a.since, a.label, tz)

    for name, func in {
        "stats": _stats, "top": _top, "me": _me, "user": _user, "hours": _hours,
        "words": _words, "emoji": _emoji, "links": _links, "media": _media,
        "replies": _replies, "reactions": _reactions, "records": _records,
        "silence": _silence, "members": _members,
    }.items():
        stat_command(name, func)

    @router.message(Command("chart"))
    async def cmd_chart(message: Message, command: CommandObject) -> None:
        if not await group_only(message):
            return
        args = Args(command)
        kind = args.words[0] if args.words else "days"
        chat_id = message.chat.id
        title_suffix = f" {args.label}"
        await message.bot.send_chat_action(chat_id, "upload_photo")

        def build() -> bytes | None:
            if kind in ("users", "top"):
                rows = stats.top_series(db, chat_id, args.since)
                return charts.users_chart(rows, "Топ участников" + title_suffix) if rows else None
            hours, _, _, heat = stats.activity_counters(db, chat_id, args.since, tz)
            if not hours:
                return None
            if kind == "hours":
                return charts.hours_chart(hours, f"Активность по часам ({tz.key})" + title_suffix)
            if kind == "heat":
                return charts.heatmap_chart(heat, "День недели × час" + title_suffix)
            return charts.daily_chart(stats.daily_series(db, chat_id, args.since, tz),
                                      "Сообщений в день" + title_suffix)

        png = await asyncio.to_thread(build)
        if png is None:
            await message.answer("Пока нет данных для графика.")
            return
        await message.answer_photo(BufferedInputFile(png, "chart.png"))

    # ---------------------------------------------------------------- админские
    async def admin_target(message: Message, args: Args) -> int | None:
        """Определить чат для админской команды и проверить права."""
        user_id = message.from_user.id if message.from_user else 0
        if message.chat.type in GROUP_TYPES:
            chat_id = message.chat.id
        elif args.chat_id:
            chat_id = args.chat_id
        else:
            chats = await db.run(db.known_chats)
            lines = ["Укажите ID чата, например: <code>/deleted -1001234567890 10</code>", ""]
            for c in chats:
                if c["type"] in GROUP_TYPES and await is_admin(message.bot, cfg, c["chat_id"], user_id):
                    lines.append(f"• {esc(c['title'])} — <code>{c['chat_id']}</code>")
            await message.answer("\n".join(lines))
            return None
        if not await is_admin(message.bot, cfg, chat_id, user_id):
            await message.answer("⛔️ Команда только для администраторов чата.")
            return None
        return chat_id

    async def deliver_private(message: Message, coro_factory) -> None:
        """Выполнить отправку в личку; в группе — сообщить, если личка закрыта."""
        try:
            await coro_factory(message.from_user.id)
            if message.chat.type in GROUP_TYPES:
                await message.reply("📬 Отправил в личные сообщения.")
        except TelegramForbiddenError:
            await message.reply("Не могу написать вам в личку — сначала откройте диалог со мной и нажмите /start.")

    @router.message(Command("deleted"))
    async def cmd_deleted(message: Message, command: CommandObject) -> None:
        args = Args(command)
        chat_id = await admin_target(message, args)
        if chat_id is None:
            return
        limit = max(1, min(args.number or 10, 50))
        uid = await resolve_user(message, args) if (args.username or args.user_id or message.reply_to_message) else None
        rows = await db.run(db.deleted_messages, chat_id, limit, uid)
        title = await db.run(db.chat_title, chat_id)

        async def send(target: int) -> None:
            if not rows:
                await message.bot.send_message(target, f"В «{esc(title)}» пока нет сохранённых удалённых сообщений."
                                               + ("" if watcher.storage_id() else
                                                  "\nℹ️ Чтобы я находил удалённые сообщения, подключите служебный "
                                                  "канал: добавьте меня администратором в приватный канал."))
                return
            await message.bot.send_message(target, f"🗑 Последние удалённые в «{esc(title)}»: {len(rows)}")
            for row in reversed(rows):
                header = deleted_header(row, title, tz) + \
                    f"\n🗑 Удалено: {datetime.fromtimestamp(row['deleted_at'], tz):%d.%m.%Y %H:%M:%S}"
                await send_message_copy(message.bot, target, row, header)
                await asyncio.sleep(0.05)

        await deliver_private(message, send)

    @router.message(Command("edits"))
    async def cmd_edits(message: Message, command: CommandObject) -> None:
        args = Args(command)
        chat_id = await admin_target(message, args)
        if chat_id is None:
            return
        limit = max(1, min(args.number or 10, 50))
        uid = await resolve_user(message, args) if (args.username or args.user_id or message.reply_to_message) else None
        rows = await db.run(db.edit_history, chat_id, limit, uid)
        title = await db.run(db.chat_title, chat_id)
        if not rows:
            text = f"В «{esc(title)}» пока нет изменённых сообщений."
        else:
            parts = [f"✏️ <b>Последние изменения</b> в «{esc(title)}»"]
            for r in rows:
                parts.append(
                    f"\n👤 {display_name(r, r['user_id'])} · "
                    f"{datetime.fromtimestamp(r['edit_date'], tz):%d.%m %H:%M}\n"
                    f"<b>было:</b> {esc(truncate(r['old_text'], 400))}\n"
                    f"<b>стало:</b> {esc(truncate(r['new_text'], 400))}"
                )
            text = "\n".join(parts)

        async def send(target: int) -> None:
            for chunk in split_text(text):
                await message.bot.send_message(target, chunk, disable_web_page_preview=True)

        await deliver_private(message, send)

    @router.message(Command("export"))
    async def cmd_export(message: Message, command: CommandObject) -> None:
        args = Args(command)
        chat_id = await admin_target(message, args)
        if chat_id is None:
            return

        def build() -> bytes:
            rows = db.query(
                """SELECT m.message_id, m.date, m.user_id, u.username, u.first_name, u.last_name,
                          m.content_type, m.text, m.reply_to, m.is_forward, m.edit_count,
                          m.deleted_at FROM messages m LEFT JOIN users u ON u.user_id=m.user_id
                   WHERE m.chat_id=? ORDER BY m.date, m.message_id""",
                (chat_id,),
            )
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["message_id", "datetime", "user_id", "username", "name", "type", "text",
                             "reply_to", "forwarded", "edits", "deleted_at"])
            for r in rows:
                writer.writerow([
                    r["message_id"], datetime.fromtimestamp(r["date"], tz).isoformat(), r["user_id"],
                    r["username"] or "", " ".join(p for p in (r["first_name"], r["last_name"]) if p),
                    r["content_type"], r["text"] or "", r["reply_to"] or "", r["is_forward"],
                    r["edit_count"],
                    datetime.fromtimestamp(r["deleted_at"], tz).isoformat() if r["deleted_at"] else "",
                ])
            return buf.getvalue().encode("utf-8-sig")

        data = await asyncio.to_thread(build)

        async def send(target: int) -> None:
            await message.bot.send_document(target, BufferedInputFile(data, f"chat_{chat_id}.csv"))

        await deliver_private(message, send)

    return router


# ============================================================================ entrypoint
async def run_bot(cfg: Config) -> None:
    if not cfg.bot_token:
        raise SystemExit("BOT_TOKEN не задан (см. .env)")
    db = Database(cfg.db_path)
    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    watcher = Watcher(cfg, db)
    dp.include_router(build_router(cfg, db, watcher))
    await bot.set_my_commands(COMMANDS)
    me = await bot.get_me()
    log.info("Бот @%s запущен, база: %s", me.username, cfg.db_path)
    if not me.can_read_all_group_messages:
        log.warning("Privacy mode включён: без прав администратора бот видит только команды. "
                    "Выключите в @BotFather (/setprivacy -> Disable) или дайте боту админку.")
    if not watcher.storage_id():
        log.warning("Служебный канал не подключён: история не загружается, удаления не отслеживаются. "
                    "Добавьте бота администратором в приватный канал.")
    background = asyncio.create_task(watcher.run(bot))
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        background.cancel()
        db.close()
        await bot.session.close()
