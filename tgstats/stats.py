"""Подсчёт статистики по истории чата. Все функции синхронные и возвращают
готовый HTML-текст для Telegram (parse_mode=HTML)."""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .db import Database
from .textutils import (
    bar, count_all, display_name, domains, emojis, esc, fmt_duration, fmt_num,
    hashtags, mentions, pct, plural, truncate, words,
)

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
CONTENT_NAMES = {
    "text": "💬 Текст", "photo": "🖼 Фото", "video": "🎬 Видео", "animation": "🎞 GIF",
    "sticker": "🩷 Стикеры", "voice": "🎤 Голосовые", "video_note": "⏺ Кружочки",
    "audio": "🎵 Аудио", "document": "📎 Файлы", "poll": "📊 Опросы",
    "location": "📍 Геолокация", "venue": "📍 Места", "contact": "👤 Контакты",
    "dice": "🎲 Кубики", "game": "🎮 Игры", "story": "📖 Истории", "other": "❔ Другое",
}
MEDALS = ["🥇", "🥈", "🥉"]


def _where(chat_id: int, since: int | None, alias: str = "") -> tuple[str, list[Any]]:
    p = f"{alias}." if alias else ""
    if since is None:
        return f"{p}chat_id=?", [chat_id]
    return f"{p}chat_id=? AND {p}date>=?", [chat_id, since]


def _local(ts: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(ts, tz)


def _fmt_dt(ts: int | None, tz: ZoneInfo, with_time: bool = True) -> str:
    if not ts:
        return "—"
    return _local(ts, tz).strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")


def _rank(i: int) -> str:
    return MEDALS[i] if i < 3 else f"{i + 1}."


def _max_streak(days: set[date]) -> tuple[int, date | None]:
    best, best_end, cur, prev = 0, None, 0, None
    for d in sorted(days):
        cur = cur + 1 if prev is not None and d - prev == timedelta(days=1) else 1
        if cur > best:
            best, best_end = cur, d
        prev = d
    return best, best_end


def _names(db: Database, user_ids) -> dict[int, Any]:
    ids = [u for u in set(user_ids) if u is not None]
    if not ids:
        return {}
    result = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows = db.query(
            f"SELECT * FROM users WHERE user_id IN ({','.join('?' * len(chunk))})", chunk
        )
        result.update({r["user_id"]: r for r in rows})
    return result


def _name(names: dict, uid: int | None, link: bool = False) -> str:
    return display_name(names.get(uid), uid, link=link)


def _no_data(label: str) -> str:
    return f"Пока нет данных {label}. Я начинаю считать с момента добавления в чат — " \
           f"старую историю можно загрузить (см. /help)."


# ======================================================================= overview
def overview(db: Database, chat_id: int, since: int | None, label: str, tz: ZoneInfo) -> str:
    w, p = _where(chat_id, since)
    row = db.query_one(
        f"""SELECT COUNT(*) n, COUNT(DISTINCT user_id) users, SUM(words) words, SUM(length) chars,
                   MIN(date) first, MAX(date) last,
                   SUM(content_type!='text') media, SUM(reply_to IS NOT NULL) replies,
                   SUM(is_forward) fwd, SUM(edit_count>0) edited, SUM(deleted_at IS NOT NULL) deleted
            FROM messages WHERE {w}""",
        p,
    )
    if not row or not row["n"]:
        return _no_data(label)
    n = row["n"]

    by_day: Counter = Counter()
    by_hour: Counter = Counter()
    for r in db.query(f"SELECT date FROM messages WHERE {w}", p):
        dt = _local(r["date"], tz)
        by_day[dt.date()] += 1
        by_hour[dt.hour] += 1
    top_day, top_day_n = by_day.most_common(1)[0]
    top_hour, top_hour_n = by_hour.most_common(1)[0]
    active_days = len(by_day)
    days = (max(by_day) - min(by_day)).days + 1

    top = db.query(
        f"""SELECT user_id, COUNT(*) n FROM messages WHERE {w}
            GROUP BY user_id ORDER BY n DESC LIMIT 5""",
        p,
    )
    names = _names(db, [r["user_id"] for r in top])
    reactions = db.query_one(
        f"SELECT COUNT(*) n FROM reactions WHERE {_where(chat_id, since)[0]}", p
    )["n"]

    lines = [
        f"📊 <b>Статистика чата</b> {esc(label)}",
        "",
        f"💬 Сообщений: <b>{fmt_num(n)}</b>",
        f"👥 Участников писало: <b>{fmt_num(row['users'])}</b>",
        f"📝 Слов: <b>{fmt_num(row['words'] or 0)}</b> · символов: <b>{fmt_num(row['chars'] or 0)}</b>",
        f"🖼 Медиа: <b>{fmt_num(row['media'] or 0)}</b> ({pct(row['media'] or 0, n)})",
        f"↩️ Ответов: <b>{fmt_num(row['replies'] or 0)}</b> · ➡️ пересылок: <b>{fmt_num(row['fwd'] or 0)}</b>",
        f"✏️ Изменено: <b>{fmt_num(row['edited'] or 0)}</b> · 🗑 удалено: <b>{fmt_num(row['deleted'] or 0)}</b>",
        f"❤️ Реакций: <b>{fmt_num(reactions)}</b>",
        "",
        f"📅 Период: {_fmt_dt(row['first'], tz, False)} — {_fmt_dt(row['last'], tz, False)}",
        f"📈 В среднем: <b>{fmt_num(round(n / days, 1))}</b> в день, активных дней {active_days} из {days}",
        f"🔥 Самый активный день: <b>{top_day:%d.%m.%Y}</b> ({fmt_num(top_day_n)})",
        f"⏰ Самый активный час: <b>{top_hour:02d}:00–{top_hour:02d}:59</b> ({pct(top_hour_n, n)})",
        "",
        "<b>Топ-5 болтунов:</b>",
    ]
    for i, r in enumerate(top):
        lines.append(f"{_rank(i)} {_name(names, r['user_id'])} — {fmt_num(r['n'])} ({pct(r['n'], n)})")
    return "\n".join(lines)


# ======================================================================= top
TOP_METRICS = {
    "messages": ("COUNT(*)", "сообщениям", ""),
    "words": ("SUM(words)", "словам", " сл."),
    "chars": ("SUM(length)", "символам", " симв."),
    "media": ("SUM(content_type!='text')", "медиа", ""),
    "stickers": ("SUM(content_type='sticker')", "стикерам", ""),
    "voice": ("SUM(content_type IN ('voice','video_note'))", "голосовым и кружкам", ""),
    "replies": ("SUM(reply_to IS NOT NULL)", "ответам", ""),
    "forwards": ("SUM(is_forward)", "пересылкам", ""),
    "avglen": ("ROUND(AVG(NULLIF(length,0)),1)", "средней длине сообщения", " симв."),
    "edits": ("SUM(edit_count>0)", "изменённым сообщениям", ""),
    "deleted": ("SUM(deleted_at IS NOT NULL)", "удалённым сообщениям", ""),
}
TOP_ALIASES = {
    "сообщения": "messages", "msg": "messages", "слова": "words", "символы": "chars",
    "медиа": "media", "стикеры": "stickers", "голосовые": "voice", "ответы": "replies",
    "пересылки": "forwards", "длина": "avglen", "правки": "edits", "удалённые": "deleted",
    "удаленные": "deleted",
}


def top_users(db: Database, chat_id: int, since: int | None, label: str, metric: str = "messages",
              limit: int = 15) -> str:
    metric = TOP_ALIASES.get(metric, metric)
    if metric not in TOP_METRICS:
        metric = "messages"
    expr, title, unit = TOP_METRICS[metric]
    w, p = _where(chat_id, since)
    having = "HAVING COUNT(*) >= 10" if metric == "avglen" else ""
    rows = db.query(
        f"""SELECT user_id, {expr} v FROM messages WHERE {w} AND user_id IS NOT NULL
            GROUP BY user_id {having} ORDER BY v DESC LIMIT ?""",
        [*p, limit],
    )
    rows = [r for r in rows if r["v"]]
    if not rows:
        return _no_data(label)
    total = db.query_one(f"SELECT {expr} v FROM messages WHERE {w}", p)["v"] or 0
    names = _names(db, [r["user_id"] for r in rows])
    top_v = rows[0]["v"]
    lines = [f"🏆 <b>Топ по {title}</b> {esc(label)}", ""]
    for i, r in enumerate(rows):
        share = "" if metric == "avglen" else f" ({pct(r['v'], total)})"
        lines.append(
            f"{_rank(i)} {_name(names, r['user_id'])} — <b>{fmt_num(r['v'])}</b>{unit}{share}\n"
            f"<code>{bar(r['v'], top_v, 16)}</code>"
        )
    lines.append("")
    lines.append("Другие рейтинги: <code>/top " + " | ".join(TOP_METRICS) + "</code>")
    return "\n".join(lines)


# ======================================================================= user
def user_profile(db: Database, chat_id: int, user_id: int, tz: ZoneInfo) -> str:
    names = _names(db, [user_id])
    name = _name(names, user_id, link=True)
    row = db.query_one(
        """SELECT COUNT(*) n, SUM(words) words, SUM(length) chars, MIN(date) first, MAX(date) last,
                  SUM(content_type!='text') media, SUM(content_type='sticker') stickers,
                  SUM(content_type IN ('voice','video_note')) voice,
                  SUM(reply_to IS NOT NULL) replies, SUM(is_forward) fwd,
                  SUM(edit_count>0) edited, SUM(deleted_at IS NOT NULL) deleted,
                  AVG(NULLIF(length,0)) avglen, MAX(length) maxlen
           FROM messages WHERE chat_id=? AND user_id=?""",
        (chat_id, user_id),
    )
    if not row or not row["n"]:
        return f"У {name} пока нет сообщений в моей базе."
    total = db.query_one("SELECT COUNT(*) n FROM messages WHERE chat_id=?", (chat_id,))["n"]
    rank = db.query_one(
        """SELECT COUNT(*) + 1 r FROM (SELECT user_id, COUNT(*) c FROM messages WHERE chat_id=?
           GROUP BY user_id) WHERE c > ?""",
        (chat_id, row["n"]),
    )["r"]
    members = db.query_one(
        "SELECT COUNT(DISTINCT user_id) n FROM messages WHERE chat_id=?", (chat_id,)
    )["n"]

    texts, days, hours, wdays = [], set(), Counter(), Counter()
    for r in db.query(
        "SELECT date, text FROM messages WHERE chat_id=? AND user_id=? ORDER BY date", (chat_id, user_id)
    ):
        dt = _local(r["date"], tz)
        days.add(dt.date())
        hours[dt.hour] += 1
        wdays[dt.weekday()] += 1
        texts.append(r["text"])
    streak, _ = _max_streak(days)
    fav_words = count_all(texts, words).most_common(7)
    fav_emoji = count_all(texts, emojis).most_common(7)
    top_hour = hours.most_common(1)[0][0]
    top_wday = wdays.most_common(1)[0][0]

    # кому чаще всего отвечает / кто чаще отвечает ему
    replies_to = db.query(
        """SELECT p.user_id uid, COUNT(*) n FROM messages m
           JOIN messages p ON p.chat_id=m.chat_id AND p.message_id=m.reply_to
           WHERE m.chat_id=? AND m.user_id=? AND p.user_id!=m.user_id
           GROUP BY p.user_id ORDER BY n DESC LIMIT 3""",
        (chat_id, user_id),
    )
    replied_by = db.query(
        """SELECT m.user_id uid, COUNT(*) n FROM messages m
           JOIN messages p ON p.chat_id=m.chat_id AND p.message_id=m.reply_to
           WHERE m.chat_id=? AND p.user_id=? AND m.user_id!=p.user_id
           GROUP BY m.user_id ORDER BY n DESC LIMIT 3""",
        (chat_id, user_id),
    )
    react_got = db.query_one(
        """SELECT COUNT(*) n FROM reactions r JOIN messages m
           ON m.chat_id=r.chat_id AND m.message_id=r.message_id
           WHERE r.chat_id=? AND m.user_id=? AND r.user_id!=m.user_id""",
        (chat_id, user_id),
    )["n"]
    react_given = db.query_one(
        "SELECT COUNT(*) n FROM reactions WHERE chat_id=? AND user_id=?", (chat_id, user_id)
    )["n"]
    others = _names(db, [r["uid"] for r in replies_to] + [r["uid"] for r in replied_by])

    active_span = (max(days) - min(days)).days + 1
    lines = [
        f"👤 <b>{name}</b>",
        "",
        f"💬 Сообщений: <b>{fmt_num(row['n'])}</b> ({pct(row['n'], total)} чата), место <b>#{rank}</b> из {members}",
        f"📝 Слов: <b>{fmt_num(row['words'] or 0)}</b> · символов: {fmt_num(row['chars'] or 0)}",
        f"📏 Средняя длина: {fmt_num(round(row['avglen'] or 0, 1))} симв., максимум {fmt_num(row['maxlen'] or 0)}",
        f"🖼 Медиа: {fmt_num(row['media'] or 0)} · 🩷 стикеров: {fmt_num(row['stickers'] or 0)} · "
        f"🎤 голосовых: {fmt_num(row['voice'] or 0)}",
        f"↩️ Ответов: {fmt_num(row['replies'] or 0)} · ➡️ пересылок: {fmt_num(row['fwd'] or 0)}",
        f"✏️ Изменено: {fmt_num(row['edited'] or 0)} · 🗑 удалено: {fmt_num(row['deleted'] or 0)}",
        f"❤️ Реакций получено: {fmt_num(react_got)} · поставлено: {fmt_num(react_given)}",
        "",
        f"📅 Первое сообщение: {_fmt_dt(row['first'], tz)}",
        f"🕐 Последнее: {_fmt_dt(row['last'], tz)}",
        f"📆 Активных дней: {len(days)} из {active_span}, в среднем {fmt_num(round(row['n'] / len(days), 1))} в активный день",
        f"🔥 Самая длинная серия: {streak} {plural(streak, 'день', 'дня', 'дней')} подряд",
        f"⏰ Любимое время: {top_hour:02d}:00, любимый день: {WEEKDAYS[top_wday]}",
    ]
    if fav_words:
        lines.append("🔤 Любимые слова: " + ", ".join(f"{esc(w)} ({c})" for w, c in fav_words))
    if fav_emoji:
        lines.append("😀 Любимые эмодзи: " + " ".join(f"{e}{c}" for e, c in fav_emoji))
    if replies_to:
        lines.append("💌 Чаще отвечает: " + ", ".join(
            f"{_name(others, r['uid'])} ({r['n']})" for r in replies_to))
    if replied_by:
        lines.append("📨 Чаще отвечают ему: " + ", ".join(
            f"{_name(others, r['uid'])} ({r['n']})" for r in replied_by))
    return "\n".join(lines)


# ======================================================================= time activity
def activity_counters(db: Database, chat_id: int, since: int | None, tz: ZoneInfo):
    w, p = _where(chat_id, since)
    hours, wdays, days = Counter(), Counter(), Counter()
    heat: Counter = Counter()
    for r in db.query(f"SELECT date FROM messages WHERE {w}", p):
        dt = _local(r["date"], tz)
        hours[dt.hour] += 1
        wdays[dt.weekday()] += 1
        days[dt.date()] += 1
        heat[(dt.weekday(), dt.hour)] += 1
    return hours, wdays, days, heat


def hours_report(db: Database, chat_id: int, since: int | None, label: str, tz: ZoneInfo) -> str:
    hours, wdays, _, _ = activity_counters(db, chat_id, since, tz)
    total = sum(hours.values())
    if not total:
        return _no_data(label)
    mh = max(hours.values())
    lines = [f"⏰ <b>Активность по часам</b> {esc(label)} ({tz.key})", "<code>"]
    for h in range(24):
        lines.append(f"{h:02d} {bar(hours[h], mh, 18):<18} {pct(hours[h], total):>5}")
    lines.append("</code>")
    mw = max(wdays.values())
    lines.append("📅 <b>По дням недели</b>")
    lines.append("<code>")
    for d in range(7):
        lines.append(f"{WEEKDAYS[d]} {bar(wdays[d], mw, 18):<18} {pct(wdays[d], total):>5}")
    lines.append("</code>")
    night = sum(hours[h] for h in range(0, 6))
    lines.append(f"🌙 Ночью (00–06) пишут {pct(night, total)} сообщений")
    return "\n".join(lines)


# ======================================================================= words & co
def _texts(db: Database, chat_id: int, since: int | None, user_id: int | None = None):
    w, p = _where(chat_id, since)
    if user_id is not None:
        w += " AND user_id=?"
        p = [*p, user_id]
    return (r["text"] for r in db.query(f"SELECT text FROM messages WHERE {w} AND text IS NOT NULL", p))


def _counter_report(title: str, counter: Counter, label: str, limit: int, fmt=esc) -> str:
    items = counter.most_common(limit)
    if not items:
        return _no_data(label)
    mx = items[0][1]
    lines = [f"{title} {esc(label)}", ""]
    for i, (k, c) in enumerate(items):
        lines.append(f"{i + 1:>2}. {fmt(k)} — <b>{fmt_num(c)}</b> <code>{bar(c, mx, 10)}</code>")
    return "\n".join(lines)


def words_report(db: Database, chat_id: int, since: int | None, label: str,
                 user_id: int | None = None, limit: int = 25) -> str:
    counter = count_all(_texts(db, chat_id, since, user_id), words)
    unique = len(counter)
    text = _counter_report("🔤 <b>Популярные слова</b>", counter, label, limit)
    if unique:
        text += f"\n\nУникальных слов: {fmt_num(unique)}"
    return text


def emoji_report(db: Database, chat_id: int, since: int | None, label: str, limit: int = 20) -> str:
    counter = count_all(_texts(db, chat_id, since), emojis)
    # эмодзи стикеров тоже учитываем
    w, p = _where(chat_id, since)
    stickers = Counter(
        r["text"] for r in db.query(
            f"SELECT text FROM messages WHERE {w} AND content_type='sticker' AND text IS NOT NULL", p)
    )
    text = _counter_report("😀 <b>Популярные эмодзи</b>", counter, label, limit, fmt=str)
    if stickers:
        text += "\n\n🩷 <b>Эмодзи стикеров:</b> " + " ".join(f"{e}{c}" for e, c in stickers.most_common(10))
    return text


def links_report(db: Database, chat_id: int, since: int | None, label: str, limit: int = 15) -> str:
    texts = list(_texts(db, chat_id, since))
    parts = [_counter_report("🔗 <b>Популярные сайты</b>", count_all(texts, domains), label, limit)]
    tags = count_all(texts, hashtags).most_common(10)
    if tags:
        parts.append("#️⃣ <b>Хэштеги:</b> " + ", ".join(f"{esc(t)} ({c})" for t, c in tags))
    ments = count_all(texts, mentions).most_common(10)
    if ments:
        parts.append("📣 <b>Чаще упоминают:</b> " + ", ".join(f"{esc(t)} ({c})" for t, c in ments))
    return "\n\n".join(parts)


def media_report(db: Database, chat_id: int, since: int | None, label: str) -> str:
    w, p = _where(chat_id, since)
    rows = db.query(
        f"SELECT content_type t, COUNT(*) n FROM messages WHERE {w} GROUP BY t ORDER BY n DESC", p
    )
    if not rows:
        return _no_data(label)
    total = sum(r["n"] for r in rows)
    mx = rows[0]["n"]
    lines = [f"🗂 <b>Типы сообщений</b> {esc(label)}", ""]
    for r in rows:
        name = CONTENT_NAMES.get(r["t"], r["t"])
        lines.append(f"{name}: <b>{fmt_num(r['n'])}</b> ({pct(r['n'], total)}) <code>{bar(r['n'], mx, 10)}</code>")
    # кто что любит
    lines.append("")
    lines.append("<b>Лидеры по типам:</b>")
    leaders = db.query(
        f"""SELECT t, user_id, n FROM (
              SELECT content_type t, user_id, COUNT(*) n,
                     ROW_NUMBER() OVER (PARTITION BY content_type ORDER BY COUNT(*) DESC) rn
              FROM messages WHERE {w} AND content_type!='text' AND user_id IS NOT NULL
              GROUP BY content_type, user_id) WHERE rn=1 ORDER BY n DESC""",
        p,
    )
    names = _names(db, [r["user_id"] for r in leaders])
    for r in leaders:
        lines.append(f"{CONTENT_NAMES.get(r['t'], r['t'])}: {_name(names, r['user_id'])} ({r['n']})")
    return "\n".join(lines)


# ======================================================================= replies
def replies_report(db: Database, chat_id: int, since: int | None, label: str, tz: ZoneInfo) -> str:
    w, p = _where(chat_id, since, "m")
    pairs = db.query(
        f"""SELECT m.user_id a, r.user_id b, COUNT(*) n FROM messages m
            JOIN messages r ON r.chat_id=m.chat_id AND r.message_id=m.reply_to
            WHERE {w} AND m.user_id!=r.user_id AND m.user_id IS NOT NULL AND r.user_id IS NOT NULL
            GROUP BY a, b""",
        p,
    )
    if not pairs:
        return _no_data(label)
    # объединяем пары в неориентированные «диалоги»
    dialog: Counter = Counter()
    for r in pairs:
        key = tuple(sorted((r["a"], r["b"])))
        dialog[key] += r["n"]
    hot = db.query(
        f"""SELECT r.message_id, r.user_id, r.text, r.content_type, COUNT(*) n FROM messages m
            JOIN messages r ON r.chat_id=m.chat_id AND r.message_id=m.reply_to
            WHERE {w} GROUP BY r.message_id ORDER BY n DESC LIMIT 5""",
        p,
    )
    delays = defaultdict(list)
    for r in db.query(
        f"""SELECT m.user_id uid, m.date - r.date d FROM messages m
            JOIN messages r ON r.chat_id=m.chat_id AND r.message_id=m.reply_to
            WHERE {w} AND m.user_id!=r.user_id AND m.date>=r.date""",
        p,
    ):
        delays[r["uid"]].append(r["d"])
    fast = sorted(
        ((uid, statistics.median(d)) for uid, d in delays.items() if len(d) >= 5),
        key=lambda x: x[1],
    )[:7]
    ids = [u for k in dialog for u in k] + [r["user_id"] for r in hot] + [u for u, _ in fast]
    names = _names(db, ids)

    lines = [f"💞 <b>Кто с кем общается</b> {esc(label)}", ""]
    for i, ((a, b), n) in enumerate(dialog.most_common(10)):
        lines.append(f"{_rank(i)} {_name(names, a)} ⇄ {_name(names, b)} — {fmt_num(n)}")
    if hot:
        lines += ["", "🔥 <b>Самые обсуждаемые сообщения:</b>"]
        link_base = _msg_link_base(chat_id)
        for r in hot:
            preview = esc(truncate(r["text"], 60)) if r["text"] else CONTENT_NAMES.get(r["content_type"], "")
            ref = f'<a href="{link_base}{r["message_id"]}">↗</a>' if link_base else ""
            lines.append(f"• {_name(names, r['user_id'])}: «{preview}» — {r['n']} отв. {ref}")
    if fast:
        lines += ["", "⚡️ <b>Быстрее всех отвечают</b> (медиана):"]
        for uid, d in fast:
            lines.append(f"• {_name(names, uid)} — {fmt_duration(d)}")
    return "\n".join(lines)


def _msg_link_base(chat_id: int) -> str | None:
    s = str(chat_id)
    if s.startswith("-100"):
        return f"https://t.me/c/{s[4:]}/"
    return None


# ======================================================================= reactions
def reactions_report(db: Database, chat_id: int, since: int | None, label: str) -> str:
    w, p = _where(chat_id, since, "r")
    total = db.query_one(f"SELECT COUNT(*) n FROM reactions r WHERE {w}", p)["n"]
    if not total:
        return (f"Пока нет реакций {esc(label)}.\n"
                "Чтобы я видел реакции, я должен быть администратором чата.")
    popular = db.query(
        f"SELECT emoji, COUNT(*) n FROM reactions r WHERE {w} GROUP BY emoji ORDER BY n DESC LIMIT 10", p
    )
    givers = db.query(
        f"SELECT user_id, COUNT(*) n FROM reactions r WHERE {w} GROUP BY user_id ORDER BY n DESC LIMIT 7", p
    )
    receivers = db.query(
        f"""SELECT m.user_id, COUNT(*) n FROM reactions r
            JOIN messages m ON m.chat_id=r.chat_id AND m.message_id=r.message_id
            WHERE {w} AND m.user_id!=r.user_id GROUP BY m.user_id ORDER BY n DESC LIMIT 7""",
        p,
    )
    best = db.query(
        f"""SELECT r.message_id, m.user_id, m.text, m.content_type, COUNT(*) n FROM reactions r
            LEFT JOIN messages m ON m.chat_id=r.chat_id AND m.message_id=r.message_id
            WHERE {w} GROUP BY r.message_id ORDER BY n DESC LIMIT 5""",
        p,
    )
    names = _names(db, [r["user_id"] for r in givers] + [r["user_id"] for r in receivers]
                   + [r["user_id"] for r in best])
    lines = [f"❤️ <b>Реакции</b> {esc(label)}: всего {fmt_num(total)}", ""]
    lines.append("Популярные: " + " ".join(f"{esc(r['emoji'])}{r['n']}" for r in popular))
    lines += ["", "🎁 <b>Щедрее всех:</b>"]
    lines += [f"{_rank(i)} {_name(names, r['user_id'])} — {r['n']}" for i, r in enumerate(givers)]
    lines += ["", "⭐️ <b>Больше всех получают:</b>"]
    lines += [f"{_rank(i)} {_name(names, r['user_id'])} — {r['n']}" for i, r in enumerate(receivers)]
    if best:
        lines += ["", "🏅 <b>Лучшие сообщения:</b>"]
        link_base = _msg_link_base(chat_id)
        for r in best:
            preview = esc(truncate(r["text"], 60)) if r["text"] else CONTENT_NAMES.get(r["content_type"] or "", "сообщение")
            ref = f' <a href="{link_base}{r["message_id"]}">↗</a>' if link_base else ""
            lines.append(f"• {_name(names, r['user_id'])}: «{preview}» — {r['n']}{ref}")
    return "\n".join(lines)


# ======================================================================= records
def records_report(db: Database, chat_id: int, since: int | None, label: str, tz: ZoneInfo) -> str:
    w, p = _where(chat_id, since)
    rows = db.query(
        f"SELECT user_id, date, length FROM messages WHERE {w} ORDER BY date, message_id", p
    )
    if not rows:
        return _no_data(label)
    chat_days: Counter = Counter()
    user_days: dict[int, set] = defaultdict(set)
    night: Counter = Counter()
    morning: Counter = Counter()
    per_user: Counter = Counter()
    flood_best: dict[int, int] = {}
    cur_user, cur_len = None, 0
    for r in rows:
        dt = _local(r["date"], tz)
        uid = r["user_id"]
        chat_days[dt.date()] += 1
        per_user[uid] += 1
        if uid is not None:
            user_days[uid].add(dt.date())
        if 0 <= dt.hour < 5:
            night[uid] += 1
        if 5 <= dt.hour < 9:
            morning[uid] += 1
        if uid == cur_user:
            cur_len += 1
        else:
            cur_user, cur_len = uid, 1
        if uid is not None and cur_len > flood_best.get(uid, 0):
            flood_best[uid] = cur_len

    longest = db.query_one(
        f"""SELECT user_id, length, date, message_id FROM messages WHERE {w}
            ORDER BY length DESC LIMIT 1""", p)
    top_day, top_day_n = chat_days.most_common(1)[0]
    chat_streak, chat_streak_end = _max_streak(set(chat_days))
    user_streaks = {u: _max_streak(d)[0] for u, d in user_days.items()}
    streak_user = max(user_streaks, key=user_streaks.get) if user_streaks else None
    flood_user = max(flood_best, key=flood_best.get) if flood_best else None
    eligible = [u for u, c in per_user.items() if c >= 20 and u is not None]
    owl = max(eligible, key=lambda u: night[u] / per_user[u], default=None)
    lark = max(eligible, key=lambda u: morning[u] / per_user[u], default=None)
    # самая долгая тишина
    gaps = [(rows[i]["date"] - rows[i - 1]["date"], rows[i - 1]["date"]) for i in range(1, len(rows))]
    longest_gap = max(gaps) if gaps else None

    names = _names(db, [longest["user_id"], streak_user, flood_user, owl, lark])
    lines = [f"🏅 <b>Рекорды чата</b> {esc(label)}", ""]
    lines.append(f"🔥 Самый активный день: <b>{top_day:%d.%m.%Y}</b> — {fmt_num(top_day_n)} "
                 f"{plural(top_day_n, 'сообщение', 'сообщения', 'сообщений')}")
    if chat_streak_end:
        start = chat_streak_end - timedelta(days=chat_streak - 1)
        lines.append(f"📆 Чат не замолкал {chat_streak} {plural(chat_streak, 'день', 'дня', 'дней')} подряд "
                     f"({start:%d.%m.%Y}–{chat_streak_end:%d.%m.%Y})")
    if longest_gap and longest_gap[0] > 0:
        lines.append(f"🤫 Самая долгая тишина: {fmt_duration(longest_gap[0])} (с {_fmt_dt(longest_gap[1], tz)})")
    if longest and longest["length"]:
        lines.append(f"📜 Самое длинное сообщение: {_name(names, longest['user_id'])} — "
                     f"{fmt_num(longest['length'])} символов ({_fmt_dt(longest['date'], tz, False)})")
    if streak_user:
        s = user_streaks[streak_user]
        lines.append(f"🗓 Самый постоянный: {_name(names, streak_user)} — {s} {plural(s, 'день', 'дня', 'дней')} подряд")
    if flood_user:
        lines.append(f"🌊 Флудер: {_name(names, flood_user)} — {flood_best[flood_user]} сообщений подряд")
    if owl and night[owl]:
        lines.append(f"🦉 Сова: {_name(names, owl)} — {pct(night[owl], per_user[owl])} сообщений с 00 до 05")
    if lark and morning[lark]:
        lines.append(f"🐦 Жаворонок: {_name(names, lark)} — {pct(morning[lark], per_user[lark])} сообщений с 05 до 09")
    return "\n".join(lines)


# ======================================================================= silence / members
def silence_report(db: Database, chat_id: int, tz: ZoneInfo, limit: int = 20) -> str:
    rows = db.query(
        """SELECT m.user_id, MAX(m.date) last, COUNT(*) n FROM messages m
           LEFT JOIN users u ON u.user_id=m.user_id
           WHERE m.chat_id=? AND m.user_id IS NOT NULL AND COALESCE(u.is_bot,0)=0
             AND m.user_id NOT IN (
                SELECT user_id FROM member_events e WHERE e.chat_id=m.chat_id AND e.id IN (
                    SELECT MAX(id) FROM member_events WHERE chat_id=m.chat_id GROUP BY user_id)
                AND e.event IN ('leave','kick'))
           GROUP BY m.user_id ORDER BY last ASC LIMIT ?""",
        (chat_id, limit),
    )
    if not rows:
        return _no_data("")
    import time as _t
    now = int(_t.time())
    names = _names(db, [r["user_id"] for r in rows])
    lines = ["🤐 <b>Дольше всех молчат</b>", ""]
    for r in rows:
        lines.append(f"• {_name(names, r['user_id'])} — {fmt_duration(now - r['last'])} "
                     f"(последнее {_fmt_dt(r['last'], tz, False)}, всего {fmt_num(r['n'])})")
    return "\n".join(lines)


def members_report(db: Database, chat_id: int, since: int | None, label: str, tz: ZoneInfo) -> str:
    w, p = _where(chat_id, since)
    counts = {r["event"]: r["n"] for r in db.query(
        f"SELECT event, COUNT(*) n FROM member_events WHERE {w} GROUP BY event", p)}
    new_writers = db.query_one(
        """SELECT COUNT(*) n FROM (SELECT user_id, MIN(date) f FROM messages WHERE chat_id=?
            GROUP BY user_id) WHERE ? IS NULL OR f >= ?""",
        (chat_id, since, since),
    )["n"]
    recent = db.query(
        f"SELECT * FROM member_events WHERE {w} ORDER BY date DESC LIMIT 10", p
    )
    names = _names(db, [r["user_id"] for r in recent])
    icons = {"join": "➕", "leave": "➖", "kick": "⛔️"}
    lines = [
        f"👥 <b>Участники</b> {esc(label)}", "",
        f"➕ Пришло: <b>{counts.get('join', 0)}</b>",
        f"➖ Ушло: <b>{counts.get('leave', 0)}</b> · ⛔️ удалено: <b>{counts.get('kick', 0)}</b>",
        f"✍️ Новых авторов (первое сообщение): <b>{new_writers}</b>",
    ]
    if recent:
        lines += ["", "<b>Последние события:</b>"]
        for r in recent:
            lines.append(f"{icons.get(r['event'], '•')} {_name(names, r['user_id'])} — {_fmt_dt(r['date'], tz)}")
    return "\n".join(lines)


# ======================================================================= data for charts
def daily_series(db: Database, chat_id: int, since: int | None, tz: ZoneInfo) -> list[tuple[date, int]]:
    _, _, days, _ = activity_counters(db, chat_id, since, tz)
    if not days:
        return []
    start, end = min(days), max(days)
    result, d = [], start
    while d <= end:
        result.append((d, days.get(d, 0)))
        d += timedelta(days=1)
    return result


def top_series(db: Database, chat_id: int, since: int | None, limit: int = 10) -> list[tuple[str, int]]:
    w, p = _where(chat_id, since)
    rows = db.query(
        f"""SELECT user_id, COUNT(*) n FROM messages WHERE {w} AND user_id IS NOT NULL
            GROUP BY user_id ORDER BY n DESC LIMIT ?""",
        [*p, limit],
    )
    names = _names(db, [r["user_id"] for r in rows])
    import html as _html
    return [(_html.unescape(_name(names, r["user_id"])), r["n"]) for r in rows]
