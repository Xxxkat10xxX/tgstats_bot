import json
import random
import time
from zoneinfo import ZoneInfo

import pytest

from tgstats import charts, stats
from tgstats.db import Database, MessageRecord, UserRecord
from tgstats.importer import import_json
from tgstats.textutils import domains, emojis, parse_period, words

TZ = ZoneInfo("Europe/Moscow")
CHAT = -1001234567890


@pytest.fixture()
def db(tmp_path):
    db = Database(tmp_path / "t.db")
    random.seed(1)
    db.upsert_chat(CHAT, "Тестовый чат", "supergroup")
    db.upsert_users([
        UserRecord(1, "alice", "Алиса"), UserRecord(2, "bob", "Боб", "Иванов"), UserRecord(3, None, "Кот"),
    ])
    now = int(time.time())
    texts = ["Привет всем 😀", "смотрите https://www.youtube.com/watch?v=1", "котики котики котики 🐱",
             "#новости важное", "@alice ответь", "длинное " * 50, None]
    recs = []
    for i in range(1, 601):
        uid = random.choice([1, 1, 1, 2, 2, 3])
        text = random.choice(texts)
        recs.append(MessageRecord(
            CHAT, i, uid, now - (600 - i) * 3600, text, "text" if text else "sticker",
            reply_to=i - 1 if i > 1 and i % 4 == 0 else None,
        ))
    db.save_messages(recs)
    db.set_reactions(CHAT, 10, 2, ["👍", "❤"], now)
    db.set_reactions(CHAT, 11, 1, ["🔥"], now)
    db.add_member_event(CHAT, 3, "join", now - 100)
    return db


def test_text_utils():
    assert words("Привет, мир! Это тест-кейс и ещё что-то") == ["привет", "мир", "тест-кейс", "что-то"]
    assert emojis("ok 👍🏽 и 👨‍👩‍👧") == ["👍🏽", "👨‍👩‍👧"]
    assert domains("go https://www.Example.com/x and t.me/chan") == ["example.com", "t.me"]
    assert parse_period("7d")[1] == "за 7d"
    assert parse_period("week")[1] == "за неделю"
    assert parse_period("all") == (None, "за всё время")
    assert parse_period("abc") is None


def test_all_reports(db):
    since, label = parse_period("30d")
    outputs = [
        stats.overview(db, CHAT, None, "за всё время", TZ),
        stats.overview(db, CHAT, since, label, TZ),
        stats.user_profile(db, CHAT, 1, TZ),
        stats.hours_report(db, CHAT, None, "", TZ),
        stats.words_report(db, CHAT, None, ""),
        stats.words_report(db, CHAT, None, "", user_id=2),
        stats.emoji_report(db, CHAT, None, ""),
        stats.links_report(db, CHAT, None, ""),
        stats.media_report(db, CHAT, None, ""),
        stats.replies_report(db, CHAT, None, "", TZ),
        stats.reactions_report(db, CHAT, None, ""),
        stats.records_report(db, CHAT, None, "", TZ),
        stats.silence_report(db, CHAT, TZ),
        stats.members_report(db, CHAT, None, "", TZ),
    ]
    for metric in stats.TOP_METRICS:
        outputs.append(stats.top_users(db, CHAT, None, "", metric))
    for text in outputs:
        assert text and len(text) < 4096
    assert "600" in outputs[0]
    assert "котики" in outputs[4]
    assert "youtube.com" in outputs[7]


def test_empty_chat(db):
    assert "нет данных" in stats.overview(db, -100999, None, "", TZ)
    assert "нет сообщений" in stats.user_profile(db, CHAT, 999, TZ)


def test_charts(db):
    for png in (
        charts.daily_chart(stats.daily_series(db, CHAT, None, TZ), "d"),
        charts.users_chart(stats.top_series(db, CHAT, None), "u"),
    ):
        assert png.startswith(b"\x89PNG")
    hours, _, _, heat = stats.activity_counters(db, CHAT, None, TZ)
    assert charts.hours_chart(hours, "h").startswith(b"\x89PNG")
    assert charts.heatmap_chart(heat, "x").startswith(b"\x89PNG")


def test_edit_and_delete(db):
    rec = MessageRecord(CHAT, 5000, 1, int(time.time()), "старый текст")
    db.save_message(rec)
    old = db.register_edit(MessageRecord(CHAT, 5000, 1, rec.date, "новый текст"), rec.date + 5)
    assert old == "старый текст"
    # повторное событие того же изменения (бот + userbot) не дублирует историю
    db.register_edit(MessageRecord(CHAT, 5000, 1, rec.date, "новый текст"), rec.date + 5)
    hist = db.edit_history(CHAT)
    assert len(hist) == 1 and hist[0]["new_text"] == "новый текст"

    rows = db.mark_deleted(CHAT, [5000, 99999])
    assert [r["message_id"] for r in rows] == [5000]
    assert rows[0]["first_name"] == "Алиса"
    assert db.mark_deleted(CHAT, [5000]) == []  # повторно не уведомляем
    assert db.deleted_messages(CHAT)[0]["text"] == "новый текст"


def test_file_id_merge(db):
    db.save_message(MessageRecord(CHAT, 7000, 1, 1, None, "photo", source="userbot"))
    db.save_message(MessageRecord(CHAT, 7000, 1, 1, None, "photo", file_id="AgAD", source="bot"))
    row = db.query_one("SELECT file_id, source FROM messages WHERE chat_id=? AND message_id=7000", (CHAT,))
    assert row["file_id"] == "AgAD" and row["source"] == "userbot"


def test_migrate(db):
    db.migrate_chat(CHAT, -100777)
    assert db.query_one("SELECT COUNT(*) n FROM messages WHERE chat_id=-100777")["n"] == 600


def test_import_json(tmp_path):
    db = Database(tmp_path / "i.db")
    export = {
        "name": "Чат", "type": "private_supergroup", "id": 555,
        "messages": [
            {"id": 1, "type": "message", "date_unixtime": "1700000000", "from": "Анна Петрова",
             "from_id": "user10", "text": ["Привет ", {"type": "bold", "text": "всем"}]},
            {"id": 2, "type": "message", "date_unixtime": "1700000100", "from": "Бот",
             "from_id": "user11", "text": "", "media_type": "sticker", "sticker_emoji": "😂",
             "reply_to_message_id": 1},
            {"id": 3, "type": "service", "date_unixtime": "1700000200", "actor_id": "user12",
             "action": "join_group_by_link"},
        ],
    }
    path = tmp_path / "result.json"
    path.write_text(json.dumps(export, ensure_ascii=False), encoding="utf-8")
    chat_id, total, added = import_json(db, path)
    assert (chat_id, total, added) == (-100555, 2, 2)
    rows = db.query("SELECT * FROM messages ORDER BY message_id")
    assert rows[0]["text"] == "Привет всем" and rows[1]["content_type"] == "sticker"
    assert rows[1]["reply_to"] == 1
    assert db.query_one("SELECT first_name, last_name FROM users WHERE user_id=10")["last_name"] == "Петрова"
    assert import_json(db, path)[2] == 0  # повторный импорт не дублирует


def test_userbot_conversion():
    from datetime import datetime, timezone

    from telethon.tl import types as tl

    from tgstats.userbot import tl_record

    now = datetime.now(timezone.utc)
    m = tl.Message(id=7, peer_id=tl.PeerChannel(123), date=now, message="ответ",
                   from_id=tl.PeerUser(5), reply_to=tl.MessageReplyHeader(reply_to_msg_id=6))
    r = tl_record(m, -100123)
    assert (r.user_id, r.reply_to, r.content_type, r.text) == (5, 6, "text", "ответ")
    # сообщение в теме форума без явного ответа — не ответ
    m2 = tl.Message(id=8, peer_id=tl.PeerChannel(123), date=now, message="в теме",
                    from_id=tl.PeerUser(5),
                    reply_to=tl.MessageReplyHeader(reply_to_msg_id=2, forum_topic=True))
    r2 = tl_record(m2, -100123)
    assert r2.reply_to is None and r2.thread_id == 2
