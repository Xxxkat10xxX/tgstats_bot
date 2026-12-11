"""Преобразование объектов aiogram в записи БД."""
from __future__ import annotations

from aiogram.types import Chat, Message, User

from .db import MessageRecord, UserRecord

KNOWN_TYPES = (
    "text", "photo", "video", "animation", "sticker", "voice", "video_note", "audio",
    "document", "poll", "location", "venue", "contact", "dice", "game", "story",
)
SERVICE_FIELDS = (
    "new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo",
    "delete_chat_photo", "group_chat_created", "supergroup_chat_created", "pinned_message",
    "migrate_to_chat_id", "migrate_from_chat_id", "message_auto_delete_timer_changed",
    "video_chat_started", "video_chat_ended", "video_chat_scheduled",
    "video_chat_participants_invited", "forum_topic_created", "forum_topic_edited",
    "forum_topic_closed", "forum_topic_reopened", "boost_added", "chat_background_set",
    "write_access_allowed", "users_shared", "chat_shared", "proximity_alert_triggered",
)


def ts(value) -> int | None:
    """datetime или int -> unix time (в aiogram date — datetime, а edit_date — int)."""
    if value is None:
        return None
    return int(value.timestamp()) if hasattr(value, "timestamp") else int(value)


def edit_ts(message: Message) -> int:
    return ts(message.edit_date) or ts(message.date)


def is_service(message: Message) -> bool:
    return any(getattr(message, f, None) for f in SERVICE_FIELDS)


def content_type(message: Message) -> str:
    # animation приходит вместе с document — проверяем первым
    if message.animation:
        return "animation"
    for t in KNOWN_TYPES[1:]:
        if getattr(message, t, None):
            return t
    if message.text is not None:
        return "text"
    return "other"


def file_info(message: Message) -> tuple[str | None, int | None, str]:
    """(file_id, file_size, расширение)"""
    if message.photo:
        p = message.photo[-1]
        return p.file_id, p.file_size, ".jpg"
    for attr, ext in (
        ("animation", ".mp4"), ("video", ".mp4"), ("voice", ".ogg"), ("video_note", ".mp4"),
        ("audio", ".mp3"), ("document", ""), ("sticker", ".webp"),
    ):
        obj = getattr(message, attr, None)
        if obj:
            name = getattr(obj, "file_name", None) or ""
            if name and "." in name:
                ext = "." + name.rsplit(".", 1)[1][:10]
            if attr == "sticker" and (obj.is_animated or obj.is_video):
                ext = ".tgs" if obj.is_animated else ".webm"
            return obj.file_id, getattr(obj, "file_size", None), ext
    return None, None, ""


def message_text(message: Message) -> str | None:
    if message.text is not None:
        return message.text
    if message.caption is not None:
        return message.caption
    if message.sticker:
        return message.sticker.emoji
    if message.poll:
        options = "; ".join(o.text for o in message.poll.options)
        return f"{message.poll.question} [{options}]"
    if message.dice:
        return f"{message.dice.emoji} {message.dice.value}"
    if message.contact:
        return f"{message.contact.first_name} {message.contact.phone_number}"
    if message.venue:
        return f"{message.venue.title}, {message.venue.address}"
    if message.location:
        return f"{message.location.latitude}, {message.location.longitude}"
    return None


def sender_id(message: Message) -> int | None:
    if message.sender_chat:
        return message.sender_chat.id
    if message.from_user:
        return message.from_user.id
    return None


def _reply_to(message: Message) -> int | None:
    reply = message.reply_to_message
    if reply is None:
        return None
    # в темах форума «ответом» считается служебное сообщение о создании темы — это не ответ
    if reply.forum_topic_created is not None:
        return None
    return reply.message_id


def to_record(message: Message, source: str = "bot") -> MessageRecord:
    file_id, _, _ = file_info(message)
    return MessageRecord(
        chat_id=message.chat.id,
        message_id=message.message_id,
        user_id=sender_id(message),
        date=int(message.date.timestamp()),
        text=message_text(message),
        content_type=content_type(message),
        reply_to=_reply_to(message),
        thread_id=message.message_thread_id,
        is_forward=message.forward_origin is not None,
        media_group=message.media_group_id,
        file_id=file_id,
        edited_at=ts(message.edit_date),
        source=source,
    )


def user_record(user: User) -> UserRecord:
    return UserRecord(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        is_bot=user.is_bot,
    )


def chat_as_user(chat: Chat) -> UserRecord:
    """Сообщения от имени канала/группы — записываем чат как «пользователя»."""
    return UserRecord(user_id=chat.id, username=chat.username, first_name=chat.title or chat.full_name)


def users_from_message(message: Message) -> list[UserRecord]:
    users = []
    if message.from_user:
        users.append(user_record(message.from_user))
    if message.sender_chat:
        users.append(chat_as_user(message.sender_chat))
    for u in message.new_chat_members or []:
        users.append(user_record(u))
    if message.left_chat_member:
        users.append(user_record(message.left_chat_member))
    reply = message.reply_to_message
    if reply and reply.from_user:
        users.append(user_record(reply.from_user))
    return users
