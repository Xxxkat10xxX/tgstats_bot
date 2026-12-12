"""Загрузка старой истории и отслеживание удалений силами самого бота.

В Bot API нет ни метода «получить историю чата», ни событий об удалении
сообщений в группах. Оба ограничения обходятся пересылкой сообщений в
служебный канал (хранилище), где бот — администратор:

* История. Бот пересылает сообщения группы по номерам (от новых к старым).
  Из пересланной копии видны автор, исходная дата, текст и медиа.
  Копия тут же удаляется из хранилища.
* Удаления. Бот пачками по 100 пытается переслать недавние сообщения.
  Telegram пропускает то, чего больше нет. Найденные пропуски проверяются
  поштучно, после чего сообщения отмечаются удалёнными, а копии стираются.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import zlib
from typing import Awaitable, Callable, TypeVar

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import (
    Message, MessageOriginChannel, MessageOriginChat, MessageOriginHiddenUser, MessageOriginUser,
)

from . import stats
from .config import Config
from .convert import chat_as_user, to_record, ts, user_record
from .db import Database, MessageRecord, UserRecord
from .notify import notify_deleted

log = logging.getLogger(__name__)
T = TypeVar("T")

SCAN_BATCH = 100
NEVER = 2**31 - 1  # checked_at для сообщений, которые нельзя переслать: больше не проверяем
PSEUDO_BASE = 2 * 10**13
MISSING_RE = re.compile(r"messages? to (forward|copy) not found|message_id_invalid|message not found", re.I)
PROTECTED_RE = re.compile(r"protected|can't be forwarded|can not be forwarded", re.I)
STORAGE_RE = re.compile(
    r"not enough rights|need administrator rights|have no rights to send|"
    r"chat_admin_required|chat_write_forbidden", re.I)


def pseudo_user_id(full_name: str) -> int:
    """ID для автора со скрытой пересылкой: известно только имя.
    Не пересекается с ID пользователей (>0) и чатов (-100…)."""
    return -(PSEUDO_BASE + zlib.crc32(full_name.strip().encode()))


def record_from_forward(fwd: Message, chat_id: int, message_id: int) -> tuple[MessageRecord, UserRecord | None]:
    """Пересланная копия → запись об исходном сообщении."""
    rec = to_record(fwd, "history")
    rec.chat_id, rec.message_id = chat_id, message_id
    rec.reply_to = rec.thread_id = rec.edited_at = None
    rec.is_forward = False
    user: UserRecord | None = None
    origin = fwd.forward_origin
    if isinstance(origin, MessageOriginUser):
        user = user_record(origin.sender_user)
    elif isinstance(origin, MessageOriginHiddenUser):
        name = origin.sender_user_name or "Скрытый пользователь"
        first, _, last = name.partition(" ")
        user = UserRecord(pseudo_user_id(name), None, first, last or None)
    elif isinstance(origin, MessageOriginChat):
        user = chat_as_user(origin.sender_chat)
    elif isinstance(origin, MessageOriginChannel):
        user = chat_as_user(origin.chat)
        rec.is_forward = True  # автопересылка из привязанного канала
    rec.user_id = user.user_id if user else None
    if origin is not None:
        rec.date = ts(origin.date)
    return rec, user


class Throttle:
    """Ограничитель частоты запросов: при ответе 429 замедляется вдвое,
    потом постепенно разгоняется обратно."""

    def __init__(self, rate: float):
        self.max_rate = max(0.1, rate)
        self.rate = self.max_rate
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def call(self, factory: Callable[[], Awaitable[T]]) -> T:
        while True:
            async with self._lock:
                now = time.monotonic()
                if self._next > now:
                    await asyncio.sleep(self._next - now)
                self._next = max(time.monotonic(), self._next) + 1 / self.rate
            try:
                result = await factory()
            except TelegramRetryAfter as e:
                self.rate = max(0.1, self.rate / 2)
                self._next = time.monotonic() + e.retry_after + 1
                log.info("Флуд-лимит Telegram: жду %s с, скорость %.2f/с", e.retry_after, self.rate)
                continue
            except (TelegramNetworkError, TelegramServerError) as e:
                log.warning("Сетевая ошибка: %s, повтор через 5 с", e)
                await asyncio.sleep(5)
                continue
            self.rate = min(self.max_rate, self.rate * 1.02)
            return result


class StorageError(Exception):
    """Проблема с каналом-хранилищем — останавливаем всё."""


class ChatUnavailable(Exception):
    """Бот потерял доступ к конкретной группе — пропускаем её."""


class Watcher:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self.throttle = Throttle(cfg.forward_rate)
        self.bot: Bot | None = None
        self.storage_problem: str | None = None
        self._wake = asyncio.Event()

    # ------------------------------------------------------------------ хранилище
    def storage_id(self) -> int | None:
        if self.cfg.storage_chat_id:
            return self.cfg.storage_chat_id
        value = self.db.get_setting("storage_chat_id")
        return int(value) if value else None

    def set_storage(self, chat_id: int | None) -> None:
        self.db.set_setting("storage_chat_id", str(chat_id) if chat_id else None)
        self.storage_problem = None
        self.wake()

    def wake(self) -> None:
        self._wake.set()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    def log_target(self) -> int | None:
        return self.cfg.log_chat_id or self.storage_id()

    async def _delete_copies(self, storage: int, ids: list[int]) -> None:
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            try:
                await self.throttle.call(lambda: self.bot.delete_messages(storage, chunk))
            except TelegramBadRequest as e:
                log.warning("Не удалось удалить служебные копии: %s", e)

    async def _check_storage_error(self, e: Exception) -> None:
        """Разобрать ошибку: виноват канал-хранилище (StorageError), группа
        (ChatUnavailable) или конкретное сообщение (ничего не бросаем)."""
        if STORAGE_RE.search(str(e)):
            self.storage_problem = str(e)
            raise StorageError(str(e)) from e
        if isinstance(e, TelegramForbiddenError):
            try:
                await self.bot.get_chat(self.storage_id())
            except TelegramAPIError as e2:
                self.storage_problem = str(e2)
                raise StorageError(str(e2)) from e
            raise ChatUnavailable(str(e)) from e
        self.storage_problem = None

    # ------------------------------------------------------------------ запуск
    async def run(self, bot: Bot) -> None:
        self.bot = bot
        await asyncio.gather(self._loop(self._scan_step, "история"),
                             self._loop(self._delete_step, "удаления"))

    async def _loop(self, step: Callable[[], Awaitable[float]], name: str) -> None:
        while True:
            try:
                pause = await step()
            except StorageError as e:
                log.error("Проблема с каналом-хранилищем (%s): %s. Повтор через 5 мин.", name, e)
                pause = 300
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Ошибка в фоновой задаче «%s»", name)
                pause = 60
            await self._sleep(pause)

    # ------------------------------------------------------------------ история
    async def _scan_step(self) -> float:
        storage = self.storage_id()
        if not self.cfg.history_scan or not storage:
            return 60
        scans = await self.db.run(self.db.pending_scans)
        if not scans:
            return 60
        for scan in scans:
            if not self.cfg.chat_allowed(scan["chat_id"]):
                continue
            try:
                await self.scan_batch(scan["chat_id"], storage)
            except ChatUnavailable as e:
                await self.db.run(self.db.update_scan, scan["chat_id"], status="error",
                                  error=f"нет доступа к чату: {e}")
        return 0.1

    async def scan_batch(self, chat_id: int, storage: int) -> None:
        db = self.db
        scan = await db.run(db.get_scan, chat_id)
        if scan is None or scan["status"] != "pending":
            return
        high = scan["next_id"]
        if high < 1:
            await self._finish_scan(chat_id)
            return
        low = max(1, high - SCAN_BATCH + 1)
        have = await db.run(db.existing_ids, chat_id, low, high)
        todo = [m for m in range(low, high + 1) if m not in have]

        # быстрая проверка: есть ли в этом блоке хоть что-то (пустые блоки пропускаем одним запросом)
        if todo:
            try:
                probe = await self.throttle.call(lambda: self.bot.forward_messages(
                    storage, chat_id, todo, disable_notification=True))
            except TelegramBadRequest as e:
                await self._check_storage_error(e)
                if PROTECTED_RE.search(str(e)):
                    await db.run(db.update_scan, chat_id, status="error",
                                 error="в чате запрещено копирование/пересылка")
                    return
                if not MISSING_RE.search(str(e)):
                    log.warning("Чат %s: ошибка пересылки %s", chat_id, e)
                    if "chat not found" in str(e).lower():
                        await db.run(db.update_scan, chat_id, status="error", error=str(e))
                        return
                probe = []
            except TelegramForbiddenError as e:
                await self._check_storage_error(e)
            await self._delete_copies(storage, [m.message_id for m in probe])
            if not probe:
                todo = []

        records: list[MessageRecord] = []
        users: dict[int, UserRecord] = {}
        copies: list[int] = []
        for mid in reversed(todo):  # от новых к старым
            try:
                fwd = await self.throttle.call(lambda mid=mid: self.bot.forward_message(
                    storage, chat_id, mid, disable_notification=True))
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                await self._check_storage_error(e)
                continue  # служебное, удалённое или недоступное сообщение
            copies.append(fwd.message_id)
            rec, user = record_from_forward(fwd, chat_id, mid)
            records.append(rec)
            if user:
                users[user.user_id] = user
        await self._delete_copies(storage, copies)
        known = {r["user_id"] for r in await db.run(
            db.query, f"SELECT user_id FROM users WHERE user_id IN ({','.join('?' * len(users))})",
            list(users)) } if users else set()
        # профили из живых сообщений точнее (есть username) — не перетираем
        await db.run(db.upsert_users, [u for uid, u in users.items() if uid not in known])
        await db.run(db.save_messages, records)
        await db.run(db.update_scan, chat_id, next_id=low - 1, found=scan["found"] + len(records))
        if low == 1:
            await self._finish_scan(chat_id)

    async def _finish_scan(self, chat_id: int) -> None:
        db = self.db
        fixed = await db.run(db.fix_forward_dates, chat_id)
        await db.run(db.update_scan, chat_id, status="done", finished_at=int(time.time()))
        scan = await db.run(db.get_scan, chat_id)
        log.info("История чата %s загружена: %s сообщений (пересланных чужих: %s)",
                 chat_id, scan["found"], fixed)
        if not self.cfg.history_announce:
            return
        if scan["found"] == 0:
            text = ("ℹ️ Не удалось загрузить старые сообщения. Скорее всего, в настройках группы "
                    "скрыта «История чата» для новых участников. Сделайте её видимой и "
                    "напишите /rescan.")
        else:
            overview = await db.run(stats.overview, db, chat_id, None, "за всё время", self.cfg.tz)
            text = f"✅ <b>История загружена</b>: {scan['found']} сообщений.\n\n{overview}"
        try:
            await self.bot.send_message(chat_id, text[:4096], parse_mode="HTML")
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось отправить итог загрузки истории: %s", e)

    # ------------------------------------------------------------------ удаления
    async def _delete_step(self) -> float:
        storage = self.storage_id()
        if not self.cfg.delete_check or not storage:
            return 60
        now = int(time.time())
        chats = await self.db.run(
            self.db.query, "SELECT chat_id FROM chats WHERE type IN ('group','supergroup')")
        for row in chats:
            chat_id = row["chat_id"]
            if not self.cfg.chat_allowed(chat_id):
                continue
            scan = await self.db.run(self.db.get_scan, chat_id)
            if scan is not None and scan["status"] == "error" and "пересылка" in (scan["error"] or ""):
                continue  # копирование запрещено — проверить нельзя
            ids = await self.db.run(self.db.due_for_check, chat_id, now,
                                    self.cfg.delete_check_days * 86400, 1000)
            try:
                for i in range(0, len(ids), 100):
                    await self.check_messages(chat_id, storage, ids[i:i + 100], now)
            except ChatUnavailable as e:
                log.warning("Чат %s недоступен, пропускаю проверку удалений: %s", chat_id, e)
        return 20

    async def check_messages(self, chat_id: int, storage: int, ids: list[int], now: int | None = None) -> list[int]:
        """Проверить, какие из сообщений удалены. Возвращает ID удалённых."""
        now = now or int(time.time())
        ids = sorted(ids)
        candidates = await self._missing(chat_id, storage, ids)
        deleted, unforwardable = [], []
        for mid in candidates:  # подтверждаем поштучно, чтобы не принять «нельзя переслать» за удаление
            try:
                fwd = await self.throttle.call(lambda mid=mid: self.bot.forward_message(
                    storage, chat_id, mid, disable_notification=True))
                await self._delete_copies(storage, [fwd.message_id])
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                await self._check_storage_error(e)
                if MISSING_RE.search(str(e)):
                    deleted.append(mid)
                else:
                    unforwardable.append(mid)
        alive = set(ids) - set(deleted) - set(unforwardable)
        await self.db.run(self.db.set_checked, chat_id, alive, now)
        if unforwardable:
            await self.db.run(self.db.set_checked, chat_id, unforwardable, NEVER)
        if deleted:
            rows = await self.db.run(self.db.mark_deleted, chat_id, deleted, now)
            log.info("Чат %s: обнаружены удалённые сообщения %s", chat_id, deleted)
            target = self.log_target()
            if rows and target:
                title = await self.db.run(self.db.chat_title, chat_id)
                await notify_deleted(self.bot, target, title, rows, self.cfg.tz)
        return deleted

    async def _missing(self, chat_id: int, storage: int, ids: list[int]) -> list[int]:
        if not ids:
            return []
        try:
            res = await self.throttle.call(lambda: self.bot.forward_messages(
                storage, chat_id, ids, disable_notification=True))
        except (TelegramBadRequest, TelegramForbiddenError) as e:
            await self._check_storage_error(e)
            if not MISSING_RE.search(str(e)):
                log.warning("Чат %s: проверка удалений не удалась: %s", chat_id, e)
                return []
            res = []
        await self._delete_copies(storage, [m.message_id for m in res])
        missing = len(ids) - len(res)
        if missing == 0:
            return []
        if missing == len(ids) or len(ids) == 1:
            return ids
        half = len(ids) // 2  # часть пропала — ищем, какая именно
        return await self._missing(chat_id, storage, ids[:half]) + \
            await self._missing(chat_id, storage, ids[half:])
