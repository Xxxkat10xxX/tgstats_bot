"""Загрузка истории и поиск удалённых через эмулятор Telegram."""
import asyncio
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import (
    DeleteMessages, ForwardMessage, ForwardMessages, GetChat, LeaveChat, SendMessage,
)
from aiogram.types import (
    Chat, ChatFullInfo, ChatMemberAdministrator, ChatMemberLeft, ChatMemberUpdated, Message,
    MessageId, MessageOriginHiddenUser, MessageOriginUser, Update, User,
)

from tgstats.bot import build_router
from tgstats.config import Config
from tgstats.db import Database
from tgstats.watcher import Watcher, pseudo_user_id

GROUP = -1001
STORAGE = -1009
T0 = 1_700_000_000
ALICE = User(id=1, is_bot=False, first_name="Алиса", username="alice")
BOB = User(id=2, is_bot=False, first_name="Боб")
STRANGER = User(id=99, is_bot=False, first_name="Чужой")
BOT_USER = User(id=42, is_bot=True, first_name="Stats")


def _dt(ts):
    return datetime.fromtimestamp(ts, timezone.utc)


class FakeTelegram(BaseSession):
    """Группа GROUP с сообщениями, канал-хранилище STORAGE."""

    def __init__(self):
        super().__init__()
        self.group: dict[int, dict] = {}
        self.unforwardable: set[int] = set()
        self.storage_alive: set[int] = set()
        self.storage_next = 1
        self.sent: list[SendMessage] = []
        self.forward_calls = 0
        self.flood_once = True
        self.kicked_from: set[int] = set()

    def _origin(self, m):
        if m.get("hidden"):
            return MessageOriginHiddenUser(date=_dt(m["date"]), sender_user_name=m["hidden"])
        return MessageOriginUser(date=_dt(m["date"]), sender_user=m["user"])

    def _copy(self, mid):
        m = self.group[mid]
        cid = self.storage_next
        self.storage_next += 1
        self.storage_alive.add(cid)
        return Message(message_id=cid, date=_dt(time.time()), chat=Chat(id=STORAGE, type="channel"),
                       text=m["text"], forward_origin=self._origin(m))

    def _ok(self, mid):
        return mid in self.group and mid not in self.unforwardable

    async def make_request(self, bot, method, timeout=None):
        if getattr(method, "from_chat_id", None) in self.kicked_from:
            raise TelegramForbiddenError(method=method, message="Forbidden: bot was kicked from the supergroup chat")
        if isinstance(method, ForwardMessage):
            self.forward_calls += 1
            if self.flood_once:
                self.flood_once = False
                raise TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=0)
            if method.message_id in self.unforwardable:
                raise TelegramBadRequest(method=method, message="Bad Request: message can't be forwarded")
            if method.message_id not in self.group:
                raise TelegramBadRequest(method=method, message="Bad Request: message to forward not found")
            return self._copy(method.message_id)
        if isinstance(method, ForwardMessages):
            assert method.message_ids == sorted(method.message_ids)
            ids = [m for m in method.message_ids if self._ok(m)]
            if not ids:
                raise TelegramBadRequest(method=method, message="Bad Request: messages to forward not found")
            return [MessageId(message_id=self._copy(m).message_id) for m in ids]
        if isinstance(method, DeleteMessages):
            assert method.chat_id == STORAGE
            self.storage_alive -= set(method.message_ids)
            return True
        if isinstance(method, SendMessage):
            self.sent.append(method)
            return Message(message_id=10_000 + len(self.sent), date=_dt(time.time()),
                           chat=Chat(id=method.chat_id, type="supergroup"), text=method.text)
        if isinstance(method, GetChat):
            return ChatFullInfo.model_construct(id=method.chat_id, type="supergroup",
                                                has_protected_content=None)
        if isinstance(method, LeaveChat):
            return True
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **kw):  # pragma: no cover
        yield b""


@pytest.fixture()
def env(tmp_path):
    cfg = Config(data_dir=tmp_path, tz=ZoneInfo("UTC"), admin_ids={1}, forward_rate=1000)
    db = Database(tmp_path / "w.db")
    tg = FakeTelegram()
    bot = Bot("42:TEST", session=tg)
    watcher = Watcher(cfg, db)
    watcher.bot = bot
    dp = Dispatcher()
    dp.include_router(build_router(cfg, db, watcher))
    return cfg, db, tg, bot, watcher, dp


def fill_group(tg):
    # пачки по 100 идут сверху: [152..251], [52..151], [1..51]; средняя пачка пустая
    for mid in list(range(1, 52)) + list(range(152, 252)):
        if mid % 7 == 0:
            continue  # «дыры»: служебные или удалённые до прихода бота сообщения
        user = ALICE if mid % 2 else BOB
        tg.group[mid] = {"user": user, "date": T0 + mid * 60, "text": f"сообщение {mid}"}
    tg.group[30] = {"hidden": "Тайный Агент", "date": T0 + 30 * 60, "text": "скрытый автор"}
    # Боб переслал в чат старое сообщение чужого человека: дата оригинала «из прошлого»
    tg.group[40] = {"user": STRANGER, "date": T0 - 86400 * 30, "text": "чужое старое"}


async def run_scan(db, watcher):
    for _ in range(20):
        await watcher.scan_batch(GROUP, STORAGE)
        if db.get_scan(GROUP)["status"] == "done":
            return
    raise AssertionError("скан не завершился")


def test_history_scan(env):
    cfg, db, tg, bot, watcher, dp = env
    fill_group(tg)
    db.upsert_chat(GROUP, "Группа", "supergroup")
    db.set_setting("storage_chat_id", str(STORAGE))
    db.ensure_scan(GROUP, 251)
    asyncio.run(run_scan(db, watcher))

    expected = len(tg.group)
    assert db.get_scan(GROUP)["found"] == expected
    assert db.query_one("SELECT COUNT(*) n FROM messages WHERE chat_id=?", (GROUP,))["n"] == expected
    assert not tg.storage_alive, "все служебные копии должны быть удалены"
    # пустой блок 151..250: одна пакетная проверка вместо 100 поштучных
    assert tg.forward_calls <= 100 + 51 + 1
    row = db.query_one("SELECT * FROM messages WHERE chat_id=? AND message_id=10", (GROUP,))
    assert row["user_id"] == 2 and row["date"] == T0 + 600 and row["text"] == "сообщение 10"
    hidden = db.query_one("SELECT * FROM messages WHERE message_id=30")
    assert hidden["user_id"] == pseudo_user_id("Тайный Агент")
    assert db.query_one("SELECT first_name FROM users WHERE user_id=?", (hidden["user_id"],))[0] == "Тайный"
    fwd = db.query_one("SELECT * FROM messages WHERE message_id=40")
    assert fwd["is_forward"] == 1 and fwd["user_id"] is None and fwd["date"] >= T0 + 39 * 60
    # итог отправлен в группу
    assert any(m.chat_id == GROUP and "История загружена" in m.text for m in tg.sent)


def test_deletion_detection(env):
    cfg, db, tg, bot, watcher, dp = env
    now = int(time.time())
    tg.flood_once = False
    db.upsert_chat(GROUP, "Группа", "supergroup")
    db.set_setting("storage_chat_id", str(STORAGE))
    db.ensure_scan(GROUP, 1)
    db.update_scan(GROUP, status="done")
    from tgstats.db import MessageRecord
    for mid in range(1, 151):
        tg.group[mid] = {"user": ALICE, "date": now - 600 + mid, "text": f"m{mid}"}
        db.save_message(MessageRecord(GROUP, mid, 1, now - 600 + mid, f"m{mid}"))
    # старое сообщение (вне окна проверки)
    db.save_message(MessageRecord(GROUP, 500, 1, now - 30 * 86400, "старое"))
    for mid in (3, 77, 78, 149):
        del tg.group[mid]
    tg.unforwardable.add(10)  # существует, но переслать нельзя — это НЕ удаление

    asyncio.run(watcher._delete_step())

    deleted = {r["message_id"] for r in db.query("SELECT message_id FROM messages WHERE deleted_at IS NOT NULL")}
    assert deleted == {3, 77, 78, 149}
    assert db.query_one("SELECT checked_at FROM messages WHERE message_id=10")[0] > now + 10**6
    assert db.query_one("SELECT checked_at FROM messages WHERE message_id=500")[0] is None
    assert not tg.storage_alive
    notes = [m.text for m in tg.sent if m.chat_id == STORAGE]
    assert len(notes) == 4 and any("m77" in t for t in notes)

    # повторный проход сразу — ничего не проверяется (ещё не пора) и не дублируется
    tg.sent.clear()
    asyncio.run(watcher._delete_step())
    assert not tg.sent


def _member_update(chat, user, old, new):
    return ChatMemberUpdated(chat=chat, from_user=user, date=_dt(time.time()),
                             old_chat_member=old, new_chat_member=new)


def _admin(user):
    return ChatMemberAdministrator(
        user=user, can_be_edited=False, is_anonymous=False, can_manage_chat=True,
        can_delete_messages=True, can_manage_video_chats=True, can_restrict_members=True,
        can_promote_members=False, can_change_info=True, can_invite_users=True,
        can_post_stories=False, can_edit_stories=False, can_delete_stories=False,
        can_post_messages=True, can_send_welcome_messages=False,
    ) if "can_send_welcome_messages" in ChatMemberAdministrator.model_fields else \
        ChatMemberAdministrator(
        user=user, can_be_edited=False, is_anonymous=False, can_manage_chat=True,
        can_delete_messages=True, can_manage_video_chats=True, can_restrict_members=True,
        can_promote_members=False, can_change_info=True, can_invite_users=True,
        can_post_stories=False, can_edit_stories=False, can_delete_stories=False,
        can_post_messages=True)


def test_storage_registration_and_join(env):
    cfg, db, tg, bot, watcher, dp = env
    channel = Chat(id=STORAGE, type="channel", title="Хранилище")
    group = Chat(id=GROUP, type="supergroup", title="Группа")

    async def scenario():
        # чужой человек пытается подключить свой канал — отказ
        await dp.feed_update(bot, Update(update_id=1, my_chat_member=_member_update(
            Chat(id=-1777, type="channel", title="Чужой"), STRANGER,
            ChatMemberLeft(user=BOT_USER), _admin(BOT_USER))))
        assert watcher.storage_id() is None
        # админ бота подключает канал
        await dp.feed_update(bot, Update(update_id=2, my_chat_member=_member_update(
            channel, ALICE, ChatMemberLeft(user=BOT_USER), _admin(BOT_USER))))
        assert watcher.storage_id() == STORAGE
        # бота добавили в группу
        await dp.feed_update(bot, Update(update_id=3, my_chat_member=_member_update(
            group, ALICE, ChatMemberLeft(user=BOT_USER), _admin(BOT_USER))))

    asyncio.run(scenario())
    scan = db.get_scan(GROUP)
    greeting = [m for m in tg.sent if m.chat_id == GROUP][0]
    assert scan["status"] == "pending" and scan["max_id"] == 10_000 + len(tg.sent) - 1
    assert "загружать историю" in greeting.text


def test_pseudo_user_merged_on_live_message(env):
    cfg, db, tg, bot, watcher, dp = env
    from tgstats.db import MessageRecord, UserRecord
    pid = pseudo_user_id("Тайный Агент")
    db.upsert_users([UserRecord(pid, None, "Тайный", "Агент")])
    db.save_message(MessageRecord(GROUP, 5, pid, T0, "из истории"))
    user = User(id=555, is_bot=False, first_name="Тайный", last_name="Агент")
    msg = Message(message_id=6, date=_dt(time.time()), chat=Chat(id=GROUP, type="supergroup", title="Г"),
                  from_user=user, text="я тут")
    asyncio.run(dp.feed_update(bot, Update(update_id=10, message=msg)))
    assert db.query_one("SELECT user_id FROM messages WHERE message_id=5")[0] == 555
    # живое сообщение в супергруппе запускает загрузку истории
    assert db.get_scan(GROUP)["max_id"] == 6


def test_kicked_from_one_group(env):
    cfg, db, tg, bot, watcher, dp = env
    from tgstats.db import MessageRecord
    now = int(time.time())
    tg.flood_once = False
    db.set_setting("storage_chat_id", str(STORAGE))
    other = -1002
    db.upsert_chat(GROUP, "Группа", "supergroup")
    db.upsert_chat(other, "Другая", "supergroup")
    tg.kicked_from.add(GROUP)
    db.save_message(MessageRecord(GROUP, 1, 1, now, "a"))
    db.save_message(MessageRecord(other, 1, 1, now, "b"))  # в «другой» группе сообщения нет — удалено
    db.ensure_scan(GROUP, 10)
    asyncio.run(watcher._delete_step())
    asyncio.run(watcher._scan_step())
    assert db.query_one("SELECT deleted_at FROM messages WHERE chat_id=?", (other,))[0] is not None
    assert db.query_one("SELECT deleted_at FROM messages WHERE chat_id=?", (GROUP,))[0] is None
    assert db.get_scan(GROUP)["status"] == "error"
    assert watcher.storage_problem is None
