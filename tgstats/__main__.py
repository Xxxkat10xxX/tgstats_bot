"""Точка входа: python -m tgstats <команда>

  bot                         запустить бота (по умолчанию)
  userbot                     запустить userbot (ловит удаления в группах)
  userbot-login               войти в аккаунт для userbot (интерактивно)
  userbot-chats               показать группы аккаунта и их ID
  import-history CHAT [-n N]  выгрузить историю чата через userbot
  import-json FILE [--chat-id ID]  импорт экспорта Telegram Desktop (result.json)
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="tgstats", description="Бот статистики Telegram-чатов")
    parser.add_argument("--env", help="путь к .env (по умолчанию ./.env)")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("bot", help="запустить бота")
    sub.add_parser("userbot", help="запустить userbot")
    sub.add_parser("userbot-login", help="авторизовать userbot")
    sub.add_parser("userbot-chats", help="список групп аккаунта")
    p = sub.add_parser("import-history", help="выгрузить историю через userbot")
    p.add_argument("chat", help="ID чата (-100…) или @username")
    p.add_argument("-n", "--limit", type=int, default=None, help="сколько последних сообщений (по умолчанию все)")
    p = sub.add_parser("import-json", help="импорт экспорта Telegram Desktop")
    p.add_argument("file", help="путь к result.json")
    p.add_argument("--chat-id", type=int, default=None, help="ID чата в боте (см. /id), если отличается")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)

    from .config import load_config
    cfg = load_config(args.env)
    cmd = args.cmd or "bot"

    if cmd == "bot":
        from .bot import run_bot
        asyncio.run(run_bot(cfg))
    elif cmd == "userbot":
        from .userbot import run_userbot
        asyncio.run(run_userbot(cfg))
    elif cmd == "userbot-login":
        from .userbot import login
        asyncio.run(login(cfg))
    elif cmd == "userbot-chats":
        from .userbot import list_chats
        asyncio.run(list_chats(cfg))
    elif cmd == "import-history":
        from .userbot import import_history
        asyncio.run(import_history(cfg, args.chat, args.limit))
    elif cmd == "import-json":
        from .db import Database
        from .importer import import_json
        db = Database(cfg.db_path)
        chat_id, total, added = import_json(db, args.file, args.chat_id)
        print(f"✅ Чат {chat_id}: сообщений в файле {total}, добавлено новых {added}")
        db.close()


if __name__ == "__main__":
    main()
