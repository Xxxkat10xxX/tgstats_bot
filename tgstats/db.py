"""Хранилище SQLite. Один файл БД используется ботом, userbot'ом и импортёром.

Все методы синхронные: из asyncio-кода вызывайте их через ``asyncio.to_thread``
(см. ``Database.run``). WAL-режим позволяет нескольким процессам писать/читать
одновременно.
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

T = TypeVar("T")

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_id     INTEGER PRIMARY KEY,
    title       TEXT,
    type        TEXT,
    added_at    INTEGER
);

CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    last_name   TEXT,
    is_bot      INTEGER DEFAULT 0,
    updated_at  INTEGER
);

CREATE TABLE IF NOT EXISTS messages (
    chat_id       INTEGER NOT NULL,
    message_id    INTEGER NOT NULL,
    user_id       INTEGER,
    date          INTEGER NOT NULL,
    text          TEXT,
    content_type  TEXT NOT NULL DEFAULT 'text',
    reply_to      INTEGER,
    thread_id     INTEGER,
    is_forward    INTEGER DEFAULT 0,
    media_group   TEXT,
    file_id       TEXT,
    file_path     TEXT,
    length        INTEGER DEFAULT 0,
    words         INTEGER DEFAULT 0,
    edited_at     INTEGER,
    edit_count    INTEGER DEFAULT 0,
    deleted_at    INTEGER,
    source        TEXT DEFAULT 'bot',
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS ix_messages_chat_date ON messages(chat_id, date);
CREATE INDEX IF NOT EXISTS ix_messages_chat_user ON messages(chat_id, user_id);
CREATE INDEX IF NOT EXISTS ix_messages_deleted ON messages(chat_id, deleted_at) WHERE deleted_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS edits (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    edit_date   INTEGER NOT NULL,
    old_text    TEXT,
    new_text    TEXT
);
CREATE INDEX IF NOT EXISTS ix_edits_msg ON edits(chat_id, message_id);

CREATE TABLE IF NOT EXISTS reactions (
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    emoji       TEXT NOT NULL,
    date        INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id, user_id, emoji)
);
CREATE INDEX IF NOT EXISTS ix_reactions_chat ON reactions(chat_id, date);

CREATE TABLE IF NOT EXISTS member_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    event       TEXT NOT NULL,       -- join / leave / kick
    date        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_member_events_chat ON member_events(chat_id, date);

CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT
);

-- прогресс загрузки старой истории (бот пересылает сообщения по номерам)
CREATE TABLE IF NOT EXISTS history_scans (
    chat_id      INTEGER PRIMARY KEY,
    max_id       INTEGER NOT NULL,     -- с какого номера начали (последнее сообщение при добавлении)
    next_id      INTEGER NOT NULL,     -- следующий номер для проверки (идём вниз к 1)
    found        INTEGER DEFAULT 0,
    status       TEXT DEFAULT 'pending',  -- pending / done / error
    error        TEXT,
    started_at   INTEGER,
    finished_at  INTEGER
);

CREATE TABLE IF NOT EXISTS business_connections (
    connection_id TEXT PRIMARY KEY,
    user_id       INTEGER NOT NULL,
    user_chat_id  INTEGER NOT NULL,
    is_enabled    INTEGER DEFAULT 1
);
"""


@dataclass
class MessageRecord:
    chat_id: int
    message_id: int
    user_id: int | None
    date: int
    text: str | None = None
    content_type: str = "text"
    reply_to: int | None = None
    thread_id: int | None = None
    is_forward: bool = False
    media_group: str | None = None
    file_id: str | None = None
    file_path: str | None = None
    edited_at: int | None = None
    source: str = "bot"
    length: int = field(init=False, default=0)
    words: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        text = self.text or ""
        self.length = len(text)
        self.words = len(text.split())


@dataclass
class UserRecord:
    user_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    is_bot: bool = False


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._lock = threading.Lock()
        self._conn = self._connect()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(messages)")}
        if "checked_at" not in cols:
            # когда бот последний раз убедился, что сообщение ещё не удалено
            self._conn.execute("ALTER TABLE messages ADD COLUMN checked_at INTEGER")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_messages_alive ON messages(chat_id, date) WHERE deleted_at IS NULL"
        )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    async def run(self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Выполнить синхронный метод в пуле потоков."""
        return await asyncio.to_thread(func, *args, **kwargs)

    # ------------------------------------------------------------------ low level
    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    # ------------------------------------------------------------------ writers
    def upsert_chat(self, chat_id: int, title: str | None, type_: str | None) -> None:
        self.execute(
            """INSERT INTO chats(chat_id, title, type, added_at) VALUES (?,?,?,?)
               ON CONFLICT(chat_id) DO UPDATE SET
                 title=COALESCE(excluded.title, chats.title),
                 type=COALESCE(excluded.type, chats.type)""",
            (chat_id, title, type_, int(time.time())),
        )

    def upsert_users(self, users: Iterable[UserRecord]) -> None:
        now = int(time.time())
        rows = [
            (u.user_id, u.username, u.first_name, u.last_name, int(u.is_bot), now)
            for u in users
        ]
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                """INSERT INTO users(user_id, username, first_name, last_name, is_bot, updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     username=excluded.username,
                     first_name=COALESCE(excluded.first_name, users.first_name),
                     last_name=excluded.last_name,
                     is_bot=excluded.is_bot,
                     updated_at=excluded.updated_at""",
                rows,
            )
            self._conn.commit()

    def save_messages(self, records: Iterable[MessageRecord], replace: bool = False) -> int:
        """Сохранить сообщения. По умолчанию существующие не перезаписываются."""
        verb = "INSERT OR REPLACE" if replace else "INSERT"
        # если сообщение уже сохранено другим источником — только дополняем file_id
        conflict = "" if replace else (
            " ON CONFLICT(chat_id, message_id) DO UPDATE SET"
            " file_id=COALESCE(messages.file_id, excluded.file_id)"
            " WHERE messages.file_id IS NULL AND excluded.file_id IS NOT NULL"
        )
        rows = [
            (
                r.chat_id, r.message_id, r.user_id, r.date, r.text, r.content_type,
                r.reply_to, r.thread_id, int(r.is_forward), r.media_group, r.file_id,
                r.file_path, r.length, r.words, r.edited_at, r.source,
            )
            for r in records
        ]
        if not rows:
            return 0
        with self._lock:
            before = self._conn.total_changes
            self._conn.executemany(
                f"""{verb} INTO messages(chat_id, message_id, user_id, date, text, content_type,
                    reply_to, thread_id, is_forward, media_group, file_id, file_path,
                    length, words, edited_at, source)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?){conflict}""",
                rows,
            )
            self._conn.commit()
            return self._conn.total_changes - before

    def save_message(self, record: MessageRecord) -> bool:
        return self.save_messages([record]) > 0

    def set_file_path(self, chat_id: int, message_id: int, path: str) -> None:
        self.execute(
            "UPDATE messages SET file_path=? WHERE chat_id=? AND message_id=?",
            (path, chat_id, message_id),
        )

    def register_edit(self, record: MessageRecord, edit_date: int) -> str | None:
        """Сохранить новую версию сообщения, старый текст положить в историю.

        Возвращает старый текст (или None, если сообщения не было в базе).
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT text FROM messages WHERE chat_id=? AND message_id=?",
                (record.chat_id, record.message_id),
            ).fetchone()
            if row is None:
                record.edited_at = edit_date
                self._conn.execute(
                    """INSERT OR IGNORE INTO messages(chat_id, message_id, user_id, date, text,
                       content_type, reply_to, thread_id, is_forward, media_group, file_id,
                       length, words, edited_at, edit_count, source)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                    (
                        record.chat_id, record.message_id, record.user_id, record.date,
                        record.text, record.content_type, record.reply_to, record.thread_id,
                        int(record.is_forward), record.media_group, record.file_id,
                        record.length, record.words, edit_date, record.source,
                    ),
                )
                self._conn.execute(
                    "INSERT INTO edits(chat_id, message_id, edit_date, old_text, new_text) VALUES (?,?,?,?,?)",
                    (record.chat_id, record.message_id, edit_date, None, record.text),
                )
                self._conn.commit()
                return None
            old_text = row["text"]
            if old_text == record.text:
                # Изменилось что-то кроме текста (например, медиа) — отметим без истории текста
                self._conn.execute(
                    """UPDATE messages SET edited_at=?, file_id=COALESCE(?, file_id)
                       WHERE chat_id=? AND message_id=?""",
                    (edit_date, record.file_id, record.chat_id, record.message_id),
                )
                self._conn.commit()
                return old_text
            self._conn.execute(
                "INSERT INTO edits(chat_id, message_id, edit_date, old_text, new_text) VALUES (?,?,?,?,?)",
                (record.chat_id, record.message_id, edit_date, old_text, record.text),
            )
            self._conn.execute(
                """UPDATE messages SET text=?, length=?, words=?, edited_at=?,
                       edit_count=edit_count+1, file_id=COALESCE(?, file_id)
                   WHERE chat_id=? AND message_id=?""",
                (
                    record.text, record.length, record.words, edit_date, record.file_id,
                    record.chat_id, record.message_id,
                ),
            )
            self._conn.commit()
            return old_text

    def mark_deleted(self, chat_id: int, message_ids: Iterable[int], when: int | None = None) -> list[sqlite3.Row]:
        """Отметить сообщения удалёнными. Возвращает строки, которые были найдены
        в базе и ещё не были отмечены (то есть «новые» удаления)."""
        ids = list(message_ids)
        if not ids:
            return []
        when = when or int(time.time())
        placeholders = ",".join("?" * len(ids))
        with self._lock:
            rows = self._conn.execute(
                f"""SELECT m.*, u.username, u.first_name, u.last_name
                    FROM messages m LEFT JOIN users u ON u.user_id = m.user_id
                    WHERE m.chat_id=? AND m.message_id IN ({placeholders}) AND m.deleted_at IS NULL
                    ORDER BY m.message_id""",
                (chat_id, *ids),
            ).fetchall()
            self._conn.execute(
                f"""UPDATE messages SET deleted_at=?
                    WHERE chat_id=? AND message_id IN ({placeholders}) AND deleted_at IS NULL""",
                (when, chat_id, *ids),
            )
            self._conn.commit()
            return rows

    def set_reactions(self, chat_id: int, message_id: int, user_id: int, emojis: list[str], date: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM reactions WHERE chat_id=? AND message_id=? AND user_id=?",
                (chat_id, message_id, user_id),
            )
            self._conn.executemany(
                "INSERT OR IGNORE INTO reactions(chat_id, message_id, user_id, emoji, date) VALUES (?,?,?,?,?)",
                [(chat_id, message_id, user_id, e, date) for e in emojis],
            )
            self._conn.commit()

    def add_member_event(self, chat_id: int, user_id: int, event: str, date: int) -> None:
        self.execute(
            "INSERT INTO member_events(chat_id, user_id, event, date) VALUES (?,?,?,?)",
            (chat_id, user_id, event, date),
        )

    def migrate_chat(self, old_chat_id: int, new_chat_id: int) -> None:
        """Группа превратилась в супергруппу — переносим историю на новый ID."""
        with self._lock:
            for table in ("messages", "edits", "reactions", "member_events"):
                self._conn.execute(
                    f"UPDATE OR IGNORE {table} SET chat_id=? WHERE chat_id=?",
                    (new_chat_id, old_chat_id),
                )
            self._conn.commit()

    def save_business_connection(self, connection_id: str, user_id: int, user_chat_id: int, enabled: bool) -> None:
        self.execute(
            """INSERT INTO business_connections(connection_id, user_id, user_chat_id, is_enabled)
               VALUES (?,?,?,?)
               ON CONFLICT(connection_id) DO UPDATE SET is_enabled=excluded.is_enabled,
                 user_chat_id=excluded.user_chat_id""",
            (connection_id, user_id, user_chat_id, int(enabled)),
        )

    def business_owner_chat(self, connection_id: str) -> int | None:
        row = self.query_one(
            "SELECT user_chat_id FROM business_connections WHERE connection_id=? AND is_enabled=1",
            (connection_id,),
        )
        return row["user_chat_id"] if row else None

    # ------------------------------------------------------------------ settings
    def get_setting(self, key: str) -> str | None:
        row = self.query_one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else None

    def set_setting(self, key: str, value: str | None) -> None:
        if value is None:
            self.execute("DELETE FROM settings WHERE key=?", (key,))
        else:
            self.execute(
                "INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ------------------------------------------------------------------ history scan
    def ensure_scan(self, chat_id: int, max_id: int) -> bool:
        """Завести задачу загрузки истории, если её ещё нет. True — если создана."""
        cur = self.execute(
            """INSERT OR IGNORE INTO history_scans(chat_id, max_id, next_id, started_at)
               VALUES (?,?,?,?)""",
            (chat_id, max_id, max_id, int(time.time())),
        )
        return cur.rowcount > 0

    def get_scan(self, chat_id: int) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM history_scans WHERE chat_id=?", (chat_id,))

    def pending_scans(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM history_scans WHERE status='pending' ORDER BY started_at")

    def update_scan(self, chat_id: int, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k}=?" for k in fields)
        self.execute(f"UPDATE history_scans SET {sets} WHERE chat_id=?", (*fields.values(), chat_id))

    def existing_ids(self, chat_id: int, low: int, high: int) -> set[int]:
        rows = self.query(
            "SELECT message_id FROM messages WHERE chat_id=? AND message_id BETWEEN ? AND ?",
            (chat_id, low, high),
        )
        return {r["message_id"] for r in rows}

    def fix_forward_dates(self, chat_id: int, tolerance: int = 120) -> int:
        """Сообщения, загруженные пересылкой, получают дату и автора *оригинала*.
        Если человек в чате переслал чужое сообщение, его дата оказывается раньше,
        чем у сообщений с меньшими номерами (номера растут со временем). Такие
        сообщения помечаем пересланными, автора убираем, дату выравниваем."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT message_id, date, source FROM messages WHERE chat_id=? ORDER BY message_id",
                (chat_id,),
            ).fetchall()
            running_max = 0
            fixes = []
            for r in rows:
                if r["source"] == "history" and running_max and r["date"] < running_max - tolerance:
                    fixes.append((running_max, chat_id, r["message_id"]))
                else:
                    running_max = max(running_max, r["date"])
            if fixes:
                self._conn.executemany(
                    """UPDATE messages SET date=?, user_id=NULL, is_forward=1, source='history-fwd'
                       WHERE chat_id=? AND message_id=?""",
                    fixes,
                )
                self._conn.commit()
            return len(fixes)

    def merge_user(self, old_id: int, new_id: int) -> int:
        """Перенести сообщения «скрытого» автора (известного только по имени) на реальный ID."""
        with self._lock:
            n = self._conn.execute("UPDATE messages SET user_id=? WHERE user_id=?", (new_id, old_id)).rowcount
            if n:
                self._conn.execute("UPDATE OR IGNORE reactions SET user_id=? WHERE user_id=?", (new_id, old_id))
                self._conn.execute("DELETE FROM users WHERE user_id=?", (old_id,))
            self._conn.commit()
            return n

    # ------------------------------------------------------------------ deletion check
    def due_for_check(self, chat_id: int, now: int, max_age: int, limit: int = 1000) -> list[int]:
        """Сообщения, которые пора проверить на удаление. Чем сообщение старше,
        тем реже проверка: интервал = возраст/10, от 1 минуты до 6 часов."""
        rows = self.query(
            """SELECT message_id FROM messages
               WHERE chat_id=? AND deleted_at IS NULL AND date>=?
                 AND (checked_at IS NULL OR checked_at < ? - MAX(60, MIN(21600, (? - date) / 10)))
               ORDER BY date DESC LIMIT ?""",
            (chat_id, now - max_age, now, now, limit),
        )
        return [r["message_id"] for r in rows]

    def set_checked(self, chat_id: int, message_ids: Iterable[int], when: int) -> None:
        ids = list(message_ids)
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                self._conn.execute(
                    f"UPDATE messages SET checked_at=? WHERE chat_id=? AND message_id IN ({','.join('?' * len(chunk))})",
                    (when, chat_id, *chunk),
                )
            self._conn.commit()

    # ------------------------------------------------------------------ readers
    def chat_title(self, chat_id: int) -> str:
        row = self.query_one("SELECT title FROM chats WHERE chat_id=?", (chat_id,))
        return (row["title"] if row else None) or str(chat_id)

    def find_user(self, chat_id: int, username: str) -> int | None:
        username = username.lstrip("@").lower()
        row = self.query_one(
            "SELECT user_id FROM users WHERE lower(username)=?", (username,)
        )
        return row["user_id"] if row else None

    def deleted_messages(self, chat_id: int, limit: int = 20, user_id: int | None = None) -> list[sqlite3.Row]:
        sql = """SELECT m.*, u.username, u.first_name, u.last_name
                 FROM messages m LEFT JOIN users u ON u.user_id = m.user_id
                 WHERE m.chat_id=? AND m.deleted_at IS NOT NULL"""
        params: list[Any] = [chat_id]
        if user_id is not None:
            sql += " AND m.user_id=?"
            params.append(user_id)
        sql += " ORDER BY m.deleted_at DESC, m.message_id DESC LIMIT ?"
        params.append(limit)
        return self.query(sql, params)

    def edit_history(self, chat_id: int, limit: int = 20, user_id: int | None = None) -> list[sqlite3.Row]:
        sql = """SELECT e.*, m.user_id, u.username, u.first_name, u.last_name
                 FROM edits e
                 LEFT JOIN messages m ON m.chat_id=e.chat_id AND m.message_id=e.message_id
                 LEFT JOIN users u ON u.user_id=m.user_id
                 WHERE e.chat_id=? AND e.old_text IS NOT NULL"""
        params: list[Any] = [chat_id]
        if user_id is not None:
            sql += " AND m.user_id=?"
            params.append(user_id)
        sql += " ORDER BY e.edit_date DESC, e.id DESC LIMIT ?"
        params.append(limit)
        return self.query(sql, params)

    def known_chats(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM chats ORDER BY chat_id")
