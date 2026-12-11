"""Прогон апдейтов через диспетчер с фейковой сессией Bot API."""
import asyncio
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    GetChatMember, SendChatAction, SendDocument, SendMessage, SendPhoto, TelegramMethod,
)
from aiogram.types import (
    BusinessMessagesDeleted, Chat, ChatMemberMember, ChatMemberOwner, Message,
    MessageReactionUpdated, ReactionTypeEmoji, Update, User,
)

from tgstats.bot import build_router
from tgstats.config import Config
from tgstats.db import Database

CHAT = Chat(id=-1001, type="supergroup", title="Группа")
ALICE = User(id=1, is_bot=False, first_name="Алиса", username="alice")
BOB = User(id=2, is_bot=False, first_name="Боб")


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls: list[TelegramMethod] = []

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, (SendMessage, SendPhoto, SendDocument)):
            return Message(message_id=10**6, date=datetime.now(timezone.utc),
                           chat=Chat(id=method.chat_id, type="private"), text="ok")
        if isinstance(method, SendChatAction):
            return True
        if isinstance(method, GetChatMember):
            if method.user_id == 1:
                return ChatMemberOwner(user=ALICE, is_anonymous=False)
            return ChatMemberMember(user=BOB)
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **kw):  # pragma: no cover
        yield b""


@pytest.fixture()
def env(tmp_path):
    cfg = Config(data_dir=tmp_path, tz=ZoneInfo("UTC"), log_chat_id=None)
    db = Database(tmp_path / "b.db")
    session = FakeSession()
    bot = Bot("42:TEST", session=session)
    dp = Dispatcher()
    dp.include_router(build_router(cfg, db))
    return dp, bot, db, session


_uid = iter(range(1, 10**6))


def msg(mid, user, text=None, reply=None, ts=None, **kw):
    return Message(message_id=mid, date=datetime.fromtimestamp(ts or time.time(), timezone.utc),
                   chat=CHAT, from_user=user, text=text, reply_to_message=reply, **kw)


async def feed(dp, bot, **update):
    await dp.feed_update(bot, Update(update_id=next(_uid), **update))


def sent_texts(session):
    return [c.text for c in session.calls if isinstance(c, SendMessage)]


def test_collect_and_commands(env):
    dp, bot, db, session = env

    async def scenario():
        first = msg(1, ALICE, "Привет, котики!")
        await feed(dp, bot, message=first)
        await feed(dp, bot, message=msg(2, BOB, "Котики лучшие 😺", reply=first))
        await feed(dp, bot, message=msg(3, BOB, "/stats"))
        await feed(dp, bot, message=msg(4, BOB, "/top words"))
        await feed(dp, bot, message=msg(5, BOB, "/me"))
        await feed(dp, bot, message=msg(6, BOB, "/user @alice"))
        await feed(dp, bot, message=msg(7, ALICE, "/words 7d"))
        await feed(dp, bot, message=msg(8, ALICE, "/chart hours"))
        # правка
        await feed(dp, bot, edited_message=msg(1, ALICE, "Привет, пёсики!",
                                               edit_date=int(time.time())))
        # реакция
        await feed(dp, bot, message_reaction=MessageReactionUpdated(
            chat=CHAT, message_id=1, user=BOB, date=datetime.now(timezone.utc),
            old_reaction=[], new_reaction=[ReactionTypeEmoji(emoji="👍")]))

    asyncio.run(scenario())
    assert db.query_one("SELECT COUNT(*) n FROM messages")["n"] == 2  # команды не сохраняются
    texts = sent_texts(session)
    assert any("Статистика чата" in t for t in texts)
    assert any("Топ по словам" in t for t in texts)
    assert any("Боб" in t and "Сообщений" in t for t in texts)  # /me
    assert any("Алиса" in t and "место" in t for t in texts)  # /user @alice
    assert any("котики" in t for t in texts)
    assert any(isinstance(c, SendPhoto) for c in session.calls)
    assert db.edit_history(-1001)[0]["old_text"] == "Привет, котики!"
    assert db.query_one("SELECT emoji FROM reactions")["emoji"] == "👍"


def test_admin_commands(env):
    dp, bot, db, session = env
    db.save_message(__import__("tgstats.db", fromlist=["MessageRecord"]).MessageRecord(
        -1001, 50, 2, int(time.time()), "секрет"))
    db.mark_deleted(-1001, [50])

    async def scenario():
        await feed(dp, bot, message=msg(51, BOB, "/deleted"))   # не админ
        await feed(dp, bot, message=msg(52, ALICE, "/deleted"))  # админ
        await feed(dp, bot, message=msg(53, ALICE, "/export"))

    asyncio.run(scenario())
    texts = sent_texts(session)
    assert any("только для администраторов" in t for t in texts)
    assert any("секрет" in t and "Удалено" in t for t in texts)
    # результат админу ушёл в личку (chat_id == user id)
    assert any(isinstance(c, SendMessage) and c.chat_id == 1 and "секрет" in c.text for c in session.calls)
    assert any(isinstance(c, SendDocument) and c.chat_id == 1 for c in session.calls)


def test_business_deleted(env):
    dp, bot, db, session = env
    private = Chat(id=777, type="private", first_name="Клиент")
    db.save_business_connection("conn1", 1, 1, True)

    async def scenario():
        await feed(dp, bot, business_message=Message(
            message_id=5, date=datetime.now(timezone.utc), chat=private,
            from_user=User(id=777, is_bot=False, first_name="Клиент"), text="удалю потом",
            business_connection_id="conn1"))
        await feed(dp, bot, deleted_business_messages=BusinessMessagesDeleted(
            business_connection_id="conn1", chat=private, message_ids=[5]))

    asyncio.run(scenario())
    assert any(isinstance(c, SendMessage) and c.chat_id == 1 and "удалю потом" in c.text
               for c in session.calls)
