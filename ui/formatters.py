from __future__ import annotations

import html
import re
from datetime import date, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from ui.icons import STATUS_BADGES

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def clip_text(text: str | None, max_len: int) -> str:
    """Slice plain text cleanly before HTML escaping."""
    if not text or max_len <= 0:
        return ""
    cleaned = str(text)
    if len(cleaned) <= max_len:
        return cleaned
    if max_len == 1:
        return cleaned[:1]
    return f"{cleaned[: max_len - 1].rstrip()}…"


def clamp_telegram_html(text: str, limit: int = 4096) -> str:
    """Keep rendered Telegram HTML within Telegram's message cap without broken entities."""
    if len(text) <= limit:
        return text
    plain = html.unescape(_HTML_TAG_RE.sub("", text))
    step_limit = min(len(plain), max(1, limit))
    while step_limit > 1:
        candidate = clip_text(plain, step_limit)
        escaped = html.escape(candidate, quote=False)
        if len(escaped) <= limit:
            return escaped
        excess = len(escaped) - limit
        step_limit = max(1, step_limit - max(1, excess))
    return html.escape(plain[:1], quote=False)[:limit]


def escape(text: str | None) -> str:
    if not text:
        return ""
    return html.escape(str(text), quote=False)


def format_money(amount: float | Decimal | int) -> str:
    try:
        dec = Decimal(str(amount))
        if not dec.is_finite():
            return "0 ₽"
        dec = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return "0 ₽"
    if dec == dec.to_integral_value():
        return f"{int(dec):,} ₽".replace(",", " ")
    whole, frac = f"{dec:,.2f}".split(".")
    return f"{whole.replace(',', ' ')},{frac} ₽"


def format_time(t: time) -> str:
    return t.strftime("%H:%M")


_RU_WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def format_date(d: date) -> str:
    return d.strftime("%d.%m.%Y")


def format_short_weekday_date(d: date) -> str:
    return f"{_RU_WEEKDAYS[d.weekday()]} {d.strftime('%d.%m')}"


def format_status(status_key: str) -> str:
    return STATUS_BADGES.get(status_key, f"[{status_key.upper()}]")
