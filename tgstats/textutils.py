"""Работа с текстом: слова, эмодзи, ссылки, форматирование."""
from __future__ import annotations

import html
import re
import time
from collections import Counter
from typing import Iterable, Mapping

import emoji as emoji_lib

WORD_RE = re.compile(r"[^\W\d_](?:[^\W_]|['’-][^\W\d_])*", re.UNICODE)
URL_RE = re.compile(r"(?:https?://|www\.)([^\s/?#:]+)", re.IGNORECASE)
TG_LINK_RE = re.compile(r"(?<![\w.])(t\.me|telegram\.me)/", re.IGNORECASE)
MENTION_RE = re.compile(r"(?<!\w)@([A-Za-z][A-Za-z0-9_]{3,31})")
HASHTAG_RE = re.compile(r"(?<!\w)#([^\W_][\w]{1,63})", re.UNICODE)

STOPWORDS_RU = set("""
а без более бы был была были было быть в вам вас весь во вот все всего всех вы где да даже для до
его ее её если есть еще ещё же за здесь и из или им их к как ко когда кто ли либо мне может мы на
надо наш не него нее неё нет ни них но ну о об однако он она они оно от очень по под при с со так
также такой там те тем то того тоже той только том ты у уже хотя чего чей чем что чтобы чье чья эта
эти это этого этой этом этот я мой моя мои мое моё твой твоя твои свой своя свои свое себя себе тебе
тебя меня нас нам вами ими нему ней ним нею них ей ему его сам сама само сами тут потом теперь тогда
вообще просто ещё вроде типа может можно нужно будет буду будем будут было есть был быть сейчас
очень почему зачем который которая которые которое которых какой какая какие какое кого кому чем
через после перед между около над про ведь вдруг разве лишь пусть пока раз всё всё-таки ага угу ок
да нет неа хм ой ах эх это всё бы ли же ведь
""".split())

STOPWORDS_EN = set("""
a about above after again against all am an and any are as at be because been before being below
between both but by can could did do does doing down during each few for from further had has have
having he her here hers herself him himself his how i if in into is it its itself just me more most
my myself no nor not now of off on once only or other our ours ourselves out over own same she should
so some such than that the their theirs them themselves then there these they this those through to
too under until up very was we were what when where which while who whom why will with would you your
yours yourself yourselves im dont its thats ok okay yes yeah lol
""".split())

STOPWORDS = STOPWORDS_RU | STOPWORDS_EN


def words(text: str | None, min_len: int = 3, stop: bool = True) -> list[str]:
    if not text:
        return []
    # ссылки и упоминания словами не считаем
    text = re.sub(r"https?://\S+|www\.\S+|@\w+", " ", text)
    result = []
    for w in WORD_RE.findall(text.lower()):
        w = w.replace("ё", "е")
        if len(w) < min_len:
            continue
        if stop and w in STOPWORDS:
            continue
        result.append(w)
    return result


def emojis(text: str | None) -> list[str]:
    if not text:
        return []
    return [item["emoji"] for item in emoji_lib.emoji_list(text)]


def domains(text: str | None) -> list[str]:
    if not text:
        return []
    result = []
    for m in URL_RE.finditer(text):
        host = m.group(1).lower()
        if host.startswith("www."):
            host = host[4:]
        result.append(host)
    for m in TG_LINK_RE.finditer(text):
        result.append(m.group(1).lower())
    return result


def hashtags(text: str | None) -> list[str]:
    if not text:
        return []
    return ["#" + h.lower() for h in HASHTAG_RE.findall(text)]


def mentions(text: str | None) -> list[str]:
    if not text:
        return []
    return ["@" + m.lower() for m in MENTION_RE.findall(text)]


def count_all(texts: Iterable[str | None], extractor) -> Counter:
    counter: Counter = Counter()
    for t in texts:
        counter.update(extractor(t))
    return counter


# ---------------------------------------------------------------- formatting
def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def display_name(row: Mapping | None, user_id: int | None = None, link: bool = False) -> str:
    """Имя пользователя из строки БД (поля first_name/last_name/username)."""
    first = last = username = None
    if row is not None:
        keys = row.keys() if hasattr(row, "keys") else row
        first = row["first_name"] if "first_name" in keys else None
        last = row["last_name"] if "last_name" in keys else None
        username = row["username"] if "username" in keys else None
        if user_id is None and "user_id" in keys:
            user_id = row["user_id"]
    name = " ".join(p for p in (first, last) if p) or (f"@{username}" if username else None)
    if not name:
        name = f"id{user_id}" if user_id else "неизвестный"
    name = esc(name)
    if link and user_id and user_id > 0:
        return f'<a href="tg://user?id={user_id}">{name}</a>'
    return name


def bar(value: float, maximum: float, width: int = 12) -> str:
    if maximum <= 0:
        return ""
    full = value / maximum * width
    blocks = "▏▎▍▌▋▊▉█"
    whole = int(full)
    rest = full - whole
    s = "█" * whole
    if rest > 0.06 and whole < width:
        s += blocks[min(int(rest * 8), 7)]
    return s or "▏"


def fmt_num(n: float) -> str:
    if isinstance(n, float) and not n.is_integer():
        return f"{n:,.1f}".replace(",", " ")
    return f"{int(n):,}".replace(",", " ")


def pct(part: float, total: float) -> str:
    if not total:
        return "0%"
    p = part / total * 100
    return f"{p:.1f}%" if p < 10 else f"{p:.0f}%"


def fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} с"
    if seconds < 3600:
        return f"{seconds // 60} мин {seconds % 60} с"
    if seconds < 86400:
        return f"{seconds // 3600} ч {seconds % 3600 // 60} мин"
    return f"{seconds // 86400} д {seconds % 86400 // 3600} ч"


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def truncate(text: str | None, limit: int = 300) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------- periods
_PERIOD_RE = re.compile(r"^(\d+)\s*([hdwmyчднмг])$", re.IGNORECASE)
_UNITS = {
    "h": 3600, "ч": 3600,
    "d": 86400, "д": 86400,
    "w": 7 * 86400, "н": 7 * 86400,
    "m": 30 * 86400, "м": 30 * 86400,
    "y": 365 * 86400, "г": 365 * 86400,
}
_NAMED = {
    "today": (86400, "за сутки"), "сегодня": (86400, "за сутки"),
    "day": (86400, "за сутки"), "день": (86400, "за сутки"),
    "week": (7 * 86400, "за неделю"), "неделя": (7 * 86400, "за неделю"),
    "month": (30 * 86400, "за месяц"), "месяц": (30 * 86400, "за месяц"),
    "year": (365 * 86400, "за год"), "год": (365 * 86400, "за год"),
}


def parse_period(arg: str | None) -> tuple[int | None, str] | None:
    """'7d' -> (since_ts, 'за 7 д'). None/'all' -> (None, 'за всё время').
    Возвращает None, если аргумент не похож на период."""
    if not arg or arg.lower() in {"all", "всё", "все"}:
        return None, "за всё время"
    a = arg.lower()
    if a in _NAMED:
        seconds, label = _NAMED[a]
        return int(time.time()) - seconds, label
    m = _PERIOD_RE.match(a)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    return int(time.time()) - n * _UNITS[unit], f"за {n}{unit}"
