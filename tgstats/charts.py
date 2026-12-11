"""Графики (PNG) через matplotlib."""
from __future__ import annotations

import io
from datetime import date

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

ACCENT = "#2a7ab9"
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def _png(fig) -> bytes:
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png", dpi=150)
    plt.close(fig)
    return buf.getvalue()


def _style(ax, title: str) -> None:
    ax.set_title(title, fontsize=13, loc="left", pad=12)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.grid(axis="y", alpha=0.25)
    ax.set_axisbelow(True)


def daily_chart(series: list[tuple[date, int]], title: str) -> bytes:
    fig, ax = plt.subplots(figsize=(10, 4.5))
    xs = [d for d, _ in series]
    ys = [n for _, n in series]
    if len(series) > 120:
        ax.plot(xs, ys, color=ACCENT, linewidth=1)
        ax.fill_between(xs, ys, color=ACCENT, alpha=0.15)
    else:
        ax.bar(xs, ys, color=ACCENT, width=0.8)
    # скользящее среднее за 7 дней
    if len(ys) >= 14:
        avg = [sum(ys[max(0, i - 6):i + 1]) / len(ys[max(0, i - 6):i + 1]) for i in range(len(ys))]
        ax.plot(xs, avg, color="#e8743b", linewidth=2, label="среднее за 7 дней")
        ax.legend(frameon=False)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m.%y"))
    fig.autofmt_xdate()
    ax.set_ylabel("сообщений")
    _style(ax, title)
    return _png(fig)


def hours_chart(hours: dict[int, int], title: str) -> bytes:
    fig, ax = plt.subplots(figsize=(10, 4.5))
    ax.bar(range(24), [hours.get(h, 0) for h in range(24)], color=ACCENT)
    ax.set_xticks(range(24))
    ax.set_xticklabels([f"{h:02d}" for h in range(24)])
    ax.set_xlabel("час")
    ax.set_ylabel("сообщений")
    _style(ax, title)
    return _png(fig)


def heatmap_chart(heat: dict[tuple[int, int], int], title: str) -> bytes:
    data = [[heat.get((d, h), 0) for h in range(24)] for d in range(7)]
    fig, ax = plt.subplots(figsize=(11, 4))
    im = ax.imshow(data, aspect="auto", cmap="Blues")
    ax.set_yticks(range(7))
    ax.set_yticklabels(WEEKDAYS)
    ax.set_xticks(range(24))
    ax.set_xticklabels([f"{h:02d}" for h in range(24)])
    ax.set_title(title, fontsize=13, loc="left", pad=12)
    fig.colorbar(im, ax=ax, fraction=0.025, pad=0.02)
    return _png(fig)


def users_chart(rows: list[tuple[str, int]], title: str) -> bytes:
    rows = list(reversed(rows))
    fig, ax = plt.subplots(figsize=(9, max(3, 0.45 * len(rows) + 1)))
    names = [n if len(n) <= 24 else n[:23] + "…" for n, _ in rows]
    values = [v for _, v in rows]
    bars = ax.barh(names, values, color=ACCENT)
    ax.bar_label(bars, padding=3, fontsize=9)
    _style(ax, title)
    ax.grid(axis="x", alpha=0.25)
    ax.grid(axis="y", visible=False)
    return _png(fig)
