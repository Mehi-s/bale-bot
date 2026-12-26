from __future__ import annotations

import io
import math
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, features

from .util import format_duration

GRID_COLUMNS = 2
GRID_ROWS = 4
PAGE_SIZE = GRID_COLUMNS * GRID_ROWS
CELL_WIDTH = 480
THUMB_HEIGHT = 270
MARGIN = 20
GAP = 16
TITLE_LINE_HEIGHT = 26
META_LINE_HEIGHT = 22
TEXT_BLOCK_HEIGHT = 10 + TITLE_LINE_HEIGHT * 2 + 8 + META_LINE_HEIGHT
CELL_HEIGHT = THUMB_HEIGHT + TEXT_BLOCK_HEIGHT
RADIUS = 12
BG = (15, 15, 15)
PLACEHOLDER = (38, 38, 38)
TEXT_MAIN = (241, 241, 241)
TEXT_MUTED = (170, 170, 170)
ACCENT = (255, 0, 51)
BADGE = (0, 0, 0)

_RTL_RE = re.compile(r"[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]")
_RTL_SPLIT_RE = re.compile(r"([\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]+)")

_FONT_FILES_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
    "C:/Windows/Fonts/tahomabd.ttf",
    "C:/Windows/Fonts/tahoma.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
)
_FONT_FILES_REGULAR = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
    "C:/Windows/Fonts/tahoma.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
)
_FONT_CACHE: dict[tuple[bool, int], tuple[Any, bool]] = {}
# Pillow wheels load libfribidi at runtime for Raqm; when present it shapes and
# reorders RTL text itself, so pre-shaped input would be processed twice.
_HAS_RAQM = bool(features.check("raqm"))

try:
    import arabic_reshaper

    _RESHAPER: Any = arabic_reshaper.ArabicReshaper(
        configuration={"delete_harakat": True, "support_zwj": False}
    )
except Exception:  # pragma: no cover - optional shaping support
    _RESHAPER = None

try:
    from bidi.algorithm import get_display as _get_display
except Exception:  # pragma: no cover - optional bidi support
    _get_display = None


def _find_font(candidates: tuple[str, ...]) -> str | None:
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return None


def _load_font(bold: bool, size: int) -> tuple[Any, bool]:
    key = (bold, size)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    path = _find_font(_FONT_FILES_BOLD if bold else _FONT_FILES_REGULAR)
    loaded: tuple[Any, bool]
    if path:
        try:
            loaded = (ImageFont.truetype(path, size=size), True)
        except OSError:
            loaded = (ImageFont.load_default(), False)
    else:
        try:
            loaded = (ImageFont.load_default(size=size), False)
        except TypeError:  # pragma: no cover - very old Pillow
            loaded = (ImageFont.load_default(), False)
    _FONT_CACHE[key] = loaded
    return loaded


def _visual(text: str, unicode_ok: bool) -> str:
    if not text:
        return ""
    if not unicode_ok:
        text = "".join(ch for ch in text if 32 <= ord(ch) < 127).strip()
        if not text:
            return ""
    if not _RTL_RE.search(text):
        return text
    shaped = _RESHAPER.reshape(text) if _RESHAPER is not None else text
    if _get_display is not None:
        try:
            return _get_display(shaped, base_dir="R").strip()
        except Exception:  # pragma: no cover - fallback below
            pass
    parts = [piece for piece in _RTL_SPLIT_RE.split(shaped) if piece]
    ordered: list[str] = []
    for piece in reversed(parts):
        if _RTL_RE.match(piece[0]):
            ordered.append(piece[::-1])
        else:
            ordered.append(piece)
    return "".join(ordered).strip()


def _display(text: str, unicode_ok: bool) -> str:
    if _HAS_RAQM and unicode_ok:
        return text
    return _visual(text, unicode_ok)


def _layout_kwargs(text: str, unicode_ok: bool) -> dict[str, Any]:
    if _HAS_RAQM and unicode_ok and _RTL_RE.search(text):
        return {"direction": "rtl", "language": "fa"}
    return {}


def _text_length(draw: ImageDraw.ImageDraw, text: str, font: Any, unicode_ok: bool) -> float:
    shown = _display(text, unicode_ok)
    kwargs = _layout_kwargs(text, unicode_ok)
    return float(draw.textlength(shown, font=font, **kwargs))


def _draw_text(
    draw: ImageDraw.ImageDraw,
    box_x: int,
    box_width: int,
    y: int,
    text: str,
    font: Any,
    fill: tuple[int, int, int],
    unicode_ok: bool,
) -> None:
    shown = _display(text, unicode_ok)
    kwargs = _layout_kwargs(text, unicode_ok)
    x = box_x
    if _RTL_RE.search(text):
        x = box_x + max(0, box_width - int(draw.textlength(shown, font=font, **kwargs)))
    draw.text((x, y), shown, font=font, fill=fill, **kwargs)


def format_views(views: Any) -> str:
    if views is None:
        return ""
    try:
        count = int(views)
    except (TypeError, ValueError):
        return ""
    if count <= 0:
        return "No views"
    if count >= 1_000_000_000:
        short = f"{count / 1_000_000_000:.1f}".rstrip("0").rstrip(".")
        return f"{short}B views"
    if count >= 1_000_000:
        short = f"{count / 1_000_000:.1f}".rstrip("0").rstrip(".")
        return f"{short}M views"
    if count >= 1_000:
        short = f"{count / 1_000:.1f}".rstrip("0").rstrip(".")
        return f"{short}K views"
    return f"{count} views"


def _fit(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: float, unicode_ok: bool) -> str:
    if _text_length(draw, text, font, unicode_ok) <= max_width:
        return text
    trimmed = text
    while trimmed:
        trimmed = trimmed[:-1].rstrip()
        candidate = trimmed + "…"
        if _text_length(draw, candidate, font, unicode_ok) <= max_width:
            return candidate
    return ""


def _wrap(
    draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: float, max_lines: int, unicode_ok: bool
) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = ""
    truncated = False
    for word in words:
        candidate = f"{current} {word}".strip()
        if not current or _text_length(draw, candidate, font, unicode_ok) <= max_width:
            current = candidate
            continue
        lines.append(current)
        if len(lines) >= max_lines:
            truncated = True
            break
        current = word
    else:
        if current:
            lines.append(current)
    if truncated and lines:
        lines[-1] = _fit(draw, lines[-1], font, max_width, unicode_ok)
        if not lines[-1].endswith("…"):
            lines[-1] += "…" if lines[-1] else "…"
        # _fit may trim the line; make sure the ellipsis still fits.
        while lines[-1] and _text_length(draw, lines[-1], font, unicode_ok) > max_width:
            base = lines[-1][:-2].rstrip() if lines[-1].endswith("…") else lines[-1][:-1]
            lines[-1] = base + "…"
    return lines


def _cover(image: Image.Image, width: int, height: int) -> Image.Image:
    ratio = max(width / image.width, height / image.height)
    resized = image.resize(
        (max(width, math.ceil(image.width * ratio)), max(height, math.ceil(image.height * ratio))),
        Image.Resampling.LANCZOS,
    )
    left = (resized.width - width) // 2
    top = (resized.height - height) // 2
    return resized.crop((left, top, left + width, top + height))


def _thumbnail_image(data: bytes | None, width: int, height: int) -> Image.Image:
    if data:
        try:
            with Image.open(io.BytesIO(data)) as opened:
                return _cover(opened.convert("RGB"), width, height)
        except Exception:  # noqa: BLE001 - broken thumbnail falls back to placeholder
            pass
    placeholder = Image.new("RGB", (width, height), PLACEHOLDER)
    draw = ImageDraw.Draw(placeholder)
    cx, cy = width // 2, height // 2
    radius = height // 6
    draw.polygon(
        [(cx - radius // 2, cy - radius), (cx - radius // 2, cy + radius), (cx + radius, cy)],
        fill=(95, 95, 95),
    )
    return placeholder


def _rounded_mask(width: int, height: int, radius: int) -> Image.Image:
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width - 1, height - 1), radius=radius, fill=255)
    return mask


def _badge(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    text: str,
    font: Any,
    *,
    fill: tuple[int, int, int],
    unicode_ok: bool,
) -> None:
    x0, y0, x1, y1 = box
    draw.rounded_rectangle((x0, y0, x1, y1), radius=6, fill=fill)
    shown = _display(text, unicode_ok)
    kwargs = _layout_kwargs(text, unicode_ok)
    bbox = draw.textbbox((0, 0), shown, font=font, **kwargs)
    tx = x0 + ((x1 - x0) - (bbox[2] - bbox[0])) // 2 - bbox[0]
    ty = y0 + ((y1 - y0) - (bbox[3] - bbox[1])) // 2 - bbox[1]
    draw.text((tx, ty), shown, font=font, fill=TEXT_MAIN, **kwargs)


def build_video_grid(videos: list[dict[str, Any]], thumbnails: list[bytes | None]) -> bytes:
    if not videos:
        raise ValueError("videos list is empty")
    items = videos[:PAGE_SIZE]
    thumbs = list(thumbnails[: len(items)]) + [None] * max(0, len(items) - len(thumbnails))
    rows = max(1, math.ceil(len(items) / GRID_COLUMNS))
    width = GRID_COLUMNS * CELL_WIDTH + 2 * MARGIN + (GRID_COLUMNS - 1) * GAP
    height = rows * CELL_HEIGHT + 2 * MARGIN + (rows - 1) * GAP
    canvas = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(canvas)

    title_font, title_unicode = _load_font(True, 20)
    meta_font, meta_unicode = _load_font(False, 15)
    badge_font, badge_unicode = _load_font(True, 16)
    index_font, index_unicode = _load_font(True, 17)
    thumb_mask = _rounded_mask(CELL_WIDTH, THUMB_HEIGHT, RADIUS)

    for position, video in enumerate(items):
        row, column = divmod(position, GRID_COLUMNS)
        x = MARGIN + column * (CELL_WIDTH + GAP)
        y = MARGIN + row * (CELL_HEIGHT + GAP)

        thumb = _thumbnail_image(thumbs[position], CELL_WIDTH, THUMB_HEIGHT)
        canvas.paste(thumb, (x, y), thumb_mask)

        number = str(position + 1)
        _badge(
            draw,
            (x + 10, y + 10, x + 44, y + 40),
            number,
            index_font,
            fill=ACCENT,
            unicode_ok=index_unicode,
        )

        duration = video.get("duration")
        duration_text = format_duration(duration) if isinstance(duration, (int, float)) and duration >= 0 else ""
        if duration_text and duration_text != "نامشخص":
            text_width = _text_length(draw, duration_text, badge_font, badge_unicode)
            box_width = int(text_width) + 18
            _badge(
                draw,
                (x + CELL_WIDTH - box_width - 8, y + THUMB_HEIGHT - 34, x + CELL_WIDTH - 8, y + THUMB_HEIGHT - 8),
                duration_text,
                badge_font,
                fill=BADGE,
                unicode_ok=badge_unicode,
            )

        text_x = x + 2
        text_width = CELL_WIDTH - 4
        title_y = y + THUMB_HEIGHT + 10
        title_lines = _wrap(
            draw,
            str(video.get("title") or "بدون عنوان"),
            title_font,
            text_width,
            2,
            title_unicode,
        )
        for line_index, line in enumerate(title_lines):
            _draw_text(
                draw,
                text_x,
                text_width,
                title_y + line_index * TITLE_LINE_HEIGHT,
                line,
                title_font,
                TEXT_MAIN,
                title_unicode,
            )

        meta_y = title_y + TITLE_LINE_HEIGHT * 2 + 8
        views_text = format_views(video.get("views"))
        channel = str(video.get("channel") or "").strip()
        meta_parts = [part for part in (views_text, channel) if part]
        if meta_parts:
            meta_text = _fit(draw, " • ".join(meta_parts), meta_font, text_width, meta_unicode)
            _draw_text(draw, text_x, text_width, meta_y, meta_text, meta_font, TEXT_MUTED, meta_unicode)

    buffer = io.BytesIO()
    canvas.save(buffer, format="JPEG", quality=82, optimize=True)
    return buffer.getvalue()


def build_channel_grid(channels: list[dict[str, Any]], thumbnails: list[bytes | None]) -> bytes:
    if not channels:
        raise ValueError("channels list is empty")
    items = channels[:PAGE_SIZE]
    thumbs = list(thumbnails[: len(items)]) + [None] * max(0, len(items) - len(thumbnails))
    rows = max(1, math.ceil(len(items) / GRID_COLUMNS))
    width = GRID_COLUMNS * CELL_WIDTH + 2 * MARGIN + (GRID_COLUMNS - 1) * GAP
    height = rows * CELL_HEIGHT + 2 * MARGIN + (rows - 1) * GAP
    canvas = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(canvas)

    title_font, title_unicode = _load_font(True, 20)
    meta_font, meta_unicode = _load_font(False, 15)
    index_font, index_unicode = _load_font(True, 17)
    avatar_size = 150
    avatar_mask = Image.new("L", (avatar_size, avatar_size), 0)
    ImageDraw.Draw(avatar_mask).ellipse((0, 0, avatar_size - 1, avatar_size - 1), fill=255)

    for position, channel in enumerate(items):
        row, column = divmod(position, GRID_COLUMNS)
        x = MARGIN + column * (CELL_WIDTH + GAP)
        y = MARGIN + row * (CELL_HEIGHT + GAP)
        draw.rounded_rectangle((x, y, x + CELL_WIDTH - 1, y + CELL_HEIGHT - 1), radius=RADIUS, fill=(24, 24, 24))

        avatar = _thumbnail_image(thumbs[position], avatar_size, avatar_size)
        avatar_x = x + (CELL_WIDTH - avatar_size) // 2
        avatar_y = y + (THUMB_HEIGHT - avatar_size) // 2
        canvas.paste(avatar, (avatar_x, avatar_y), avatar_mask)
        draw.ellipse(
            (avatar_x, avatar_y, avatar_x + avatar_size - 1, avatar_y + avatar_size - 1),
            outline=ACCENT,
            width=2,
        )
        _badge(
            draw,
            (x + 10, y + 10, x + 44, y + 40),
            str(position + 1),
            index_font,
            fill=ACCENT,
            unicode_ok=index_unicode,
        )

        text_x = x + 12
        text_width = CELL_WIDTH - 24
        title_y = y + THUMB_HEIGHT + 10
        title_lines = _wrap(
            draw,
            str(channel.get("title") or "بدون عنوان"),
            title_font,
            text_width,
            2,
            title_unicode,
        )
        for line_index, line in enumerate(title_lines):
            _draw_text(
                draw,
                text_x,
                text_width,
                title_y + line_index * TITLE_LINE_HEIGHT,
                line,
                title_font,
                TEXT_MAIN,
                title_unicode,
            )

        meta_y = title_y + TITLE_LINE_HEIGHT * 2 + 8
        parts = [
            str(channel.get("subscribers") or "").strip(),
            str(channel.get("videos") or "").strip(),
        ]
        meta = " • ".join(part for part in parts if part)
        if not meta:
            meta = str(channel.get("description") or "").strip() or "کانال یوتیوب"
        meta_text = _fit(draw, meta, meta_font, text_width, meta_unicode)
        _draw_text(draw, text_x, text_width, meta_y, meta_text, meta_font, TEXT_MUTED, meta_unicode)

    buffer = io.BytesIO()
    canvas.save(buffer, format="JPEG", quality=82, optimize=True)
    return buffer.getvalue()
