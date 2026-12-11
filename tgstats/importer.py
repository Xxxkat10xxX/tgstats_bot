"""Импорт истории из экспорта Telegram Desktop (result.json).

Telegram Desktop → ⋮ в чате → «Экспорт истории чата» → формат «JSON».
Медиа выгружать не обязательно.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .db import Database, MessageRecord, UserRecord

MEDIA_TYPES = {
    "sticker": "sticker", "animation": "animation", "video_file": "video",
    "voice_message": "voice", "video_message": "video_note", "audio_file": "audio",
}


def flatten_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(part if isinstance(part, str) else part.get("text", "") for part in value)
    return ""


def parse_from_id(value: str | None) -> int | None:
    """'user123' -> 123, 'channel456' -> -100456, 'chat789' -> -789."""
    if not value:
        return None
    for prefix, conv in (("user", lambda n: n), ("channel", lambda n: int(f"-100{n}")),
                         ("chat", lambda n: -n)):
        if value.startswith(prefix):
            return conv(int(value[len(prefix):]))
    return None


def export_chat_id(data: dict) -> int:
    raw = int(data["id"])
    kind = data.get("type", "")
    if "supergroup" in kind or "channel" in kind:
        return int(f"-100{raw}")
    if kind == "private_group":
        return -raw
    return raw


def content_type(msg: dict) -> str:
    if "photo" in msg:
        return "photo"
    if "media_type" in msg:
        return MEDIA_TYPES.get(msg["media_type"], "document")
    if "file" in msg:
        return "document"
    if "poll" in msg:
        return "poll"
    if "location_information" in msg:
        return "location"
    if "contact_information" in msg:
        return "contact"
    if "dice" in msg or msg.get("media_type") == "dice":
        return "dice"
    return "text"


def _split_name(full: str | None) -> tuple[str | None, str | None]:
    if not full:
        return None, None
    parts = full.split(" ", 1)
    return parts[0], parts[1] if len(parts) > 1 else None


def import_json(db: Database, path: str | Path, chat_id: int | None = None) -> tuple[int, int, int]:
    """Возвращает (chat_id, всего сообщений в файле, добавлено новых)."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if "messages" not in data:
        raise ValueError("В файле нет поля messages — нужен экспорт одного чата в формате JSON")
    chat_id = chat_id if chat_id is not None else export_chat_id(data)
    db.upsert_chat(chat_id, data.get("name"), data.get("type"))

    records: list[MessageRecord] = []
    users: dict[int, UserRecord] = {}
    for msg in data["messages"]:
        date = int(msg.get("date_unixtime") or 0)
        if not date:
            continue
        if msg.get("type") == "service":
            action = msg.get("action")
            actor = parse_from_id(msg.get("actor_id"))
            if action in ("invite_members", "join_group_by_link", "join_group_by_request") and actor:
                db.add_member_event(chat_id, actor, "join", date)
            elif action == "remove_members" and actor:
                db.add_member_event(chat_id, actor, "leave", date)
            continue
        uid = parse_from_id(msg.get("from_id"))
        if uid is not None and uid not in users:
            first, last = _split_name(msg.get("from"))
            users[uid] = UserRecord(uid, None, first, last)
        text = flatten_text(msg.get("text"))
        ctype = content_type(msg)
        if ctype == "sticker" and not text:
            text = msg.get("sticker_emoji")
        if ctype == "poll" and not text:
            poll = msg["poll"]
            text = f"{poll.get('question')} [{'; '.join(a.get('text', '') for a in poll.get('answers', []))}]"
        edited = msg.get("edited_unixtime")
        records.append(MessageRecord(
            chat_id=chat_id,
            message_id=int(msg["id"]),
            user_id=uid,
            date=date,
            text=text or None,
            content_type=ctype,
            reply_to=msg.get("reply_to_message_id"),
            is_forward="forwarded_from" in msg,
            edited_at=int(edited) if edited else None,
            source="import",
        ))
    # имена из экспорта не перетирают уже известные (у них нет username)
    known = {r["user_id"] for r in db.query("SELECT user_id FROM users")}
    db.upsert_users(u for uid, u in users.items() if uid not in known)
    added = db.save_messages(records)
    return chat_id, len(records), added
