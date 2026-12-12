"""Конфигурация из переменных окружения / файла .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


def _ints(value: str | None) -> set[int]:
    result: set[int] = set()
    for part in (value or "").replace(";", ",").split(","):
        part = part.strip()
        if part:
            result.add(int(part))
    return result


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "да"}


def _int_or_none(value: str | None) -> int | None:
    value = (value or "").strip()
    return int(value) if value else None


@dataclass
class Config:
    bot_token: str = ""
    admin_ids: set[int] = field(default_factory=set)
    allowed_chats: set[int] = field(default_factory=set)
    data_dir: Path = Path("./data")
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    log_chat_id: int | None = None
    log_edits: bool = False
    save_media: bool = False
    media_max_mb: int = 20
    api_id: int | None = None
    api_hash: str = ""
    storage_chat_id: int | None = None
    history_scan: bool = True
    history_announce: bool = True
    forward_rate: float = 5.0
    delete_check: bool = True
    delete_check_days: int = 7

    @property
    def db_path(self) -> Path:
        return self.data_dir / "tgstats.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def session_path(self) -> Path:
        return self.data_dir / "userbot"

    @property
    def userbot_enabled(self) -> bool:
        return bool(self.api_id and self.api_hash)

    def chat_allowed(self, chat_id: int) -> bool:
        return not self.allowed_chats or chat_id in self.allowed_chats


def load_config(env_file: str | None = None) -> Config:
    load_dotenv(env_file or os.getenv("TGSTATS_ENV", ".env"))
    env = os.environ
    cfg = Config(
        bot_token=env.get("BOT_TOKEN", "").strip(),
        admin_ids=_ints(env.get("ADMIN_IDS")),
        allowed_chats=_ints(env.get("ALLOWED_CHATS")),
        data_dir=Path(env.get("DATA_DIR", "./data")).expanduser(),
        tz=ZoneInfo(env.get("TZ", "UTC").strip() or "UTC"),
        log_chat_id=_int_or_none(env.get("LOG_CHAT_ID")),
        log_edits=_bool(env.get("LOG_EDITS")),
        save_media=_bool(env.get("SAVE_MEDIA")),
        media_max_mb=int(env.get("MEDIA_MAX_MB", "20") or 20),
        api_id=_int_or_none(env.get("API_ID")),
        api_hash=env.get("API_HASH", "").strip(),
        storage_chat_id=_int_or_none(env.get("STORAGE_CHAT_ID")),
        history_scan=_bool(env.get("HISTORY_SCAN"), True),
        history_announce=_bool(env.get("HISTORY_ANNOUNCE"), True),
        forward_rate=float(env.get("FORWARD_RATE", "5") or 5),
        delete_check=_bool(env.get("DELETE_CHECK"), True),
        delete_check_days=int(env.get("DELETE_CHECK_DAYS", "7") or 7),
    )
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg
