from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def now_utc() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime | None = None) -> str:
    value = value or now_utc()
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def tehran_day(value: datetime | None = None) -> str:
    return (value or now_utc()).astimezone(TEHRAN).date().isoformat()


def normalize_digits(value: str) -> str:
    return (value or "").translate(DIGITS)


def parse_positive_int(value: str, *, maximum: int = 10**9) -> int | None:
    text = normalize_digits((value or "").strip())
    if not text.isdigit():
        return None
    number = int(text)
    return number if 1 <= number <= maximum else None


def esc(value: object, limit: int | None = None) -> str:
    text = " ".join(str(value or "").replace("\x00", "").split())
    if limit is not None and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return html.escape(text, quote=False)


def esc_multiline(value: object, limit: int | None = None) -> str:
    lines = [" ".join(line.replace("\x00", "").split()) for line in str(value or "").splitlines()]
    text = "\n".join(line for line in lines if line)
    if limit is not None and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return html.escape(text, quote=False)


def safe_url(value: object, *, limit: int = 2048) -> str | None:
    text = str(value or "").strip()
    if not text or len(text) > limit or any(ch.isspace() or ord(ch) < 32 for ch in text):
        return None
    lower = text.lower()
    if not (lower.startswith("https://") or lower.startswith("http://")):
        return None
    return text


def format_bytes(value: int | float | None) -> str:
    if value is None:
        return "نامشخص"
    size = float(value)
    if size < 1024:
        return f"{size:.0f} بایت"
    if size < 1024**2:
        return f"{size / 1024:.1f} کیلوبایت"
    if size < 1024**3:
        return f"{size / 1024**2:.1f} مگابایت"
    return f"{size / 1024**3:.2f} گیگابایت"


def format_duration(seconds: int | float | None) -> str:
    if seconds is None or seconds < 0:
        return "نامشخص"
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def format_tehran(value: str | datetime | None, *, with_time: bool = True) -> str:
    parsed = parse_iso(value) if isinstance(value, str) else value
    if parsed is None:
        return "نامشخص"
    local = parsed.astimezone(TEHRAN)
    return local.strftime("%Y-%m-%d %H:%M" if with_time else "%Y-%m-%d")


def normalize_code(value: str) -> str:
    code = normalize_digits((value or "").strip().upper())
    return code if re.fullmatch(r"[A-Z0-9_-]{3,24}", code) else ""


def chunk_text(text: str, limit: int = 3500) -> list[str]:
    """Split text without cutting HTML entities in the middle."""
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        piece = text[:cut].rstrip()
        chunks.append(piece)
        text = text[cut:].lstrip()
    return chunks
