from __future__ import annotations

import io
import sys

import pytest
from PIL import Image, ImageDraw

from bale_bot import grid
from bale_bot.grid import PAGE_SIZE, _visual, build_channel_grid, build_video_grid, format_views


def _video(index: int) -> dict:
    return {
        "id": f"vid{index:07d}"[:11],
        "title": f"عنوان ویدیوی شماره {index} برای آزمایش شبکه",
        "channel": "کانال نمونه",
        "url": f"https://www.youtube.com/watch?v=vid{index:07d}",
        "duration": 60 + index,
        "views": index * 1_000_000 + 500,
        "thumbnail": f"https://i.ytimg.com/vi/vid{index:07d}/hqdefault.jpg",
    }


def test_format_views_scales_and_handles_missing() -> None:
    assert format_views(None) == ""
    assert format_views("bad") == ""
    assert format_views(0) == "No views"
    assert format_views(999) == "999 views"
    assert format_views(12_000) == "12K views"
    assert format_views(1_250_000) == "1.2M views"
    assert format_views(3_000_000_000) == "3B views"


def test_build_video_grid_full_page_dimensions_and_jpeg() -> None:
    videos = [_video(index) for index in range(1, PAGE_SIZE + 1)]
    data = build_video_grid(videos, [None] * PAGE_SIZE)
    assert data[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        assert image.size == (1016, 1536)


def test_build_video_grid_partial_page_with_thumbnail_bytes() -> None:
    thumb = io.BytesIO()
    Image.new("RGB", (320, 180), (200, 30, 30)).save(thumb, format="PNG")
    videos = [_video(1), _video(2), _video(3)]
    data = build_video_grid(videos, [thumb.getvalue(), b"not-an-image", None])
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (1016, 780)


def test_build_video_grid_more_than_page_truncates() -> None:
    videos = [_video(index) for index in range(1, 13)]
    data = build_video_grid(videos, [])
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == (1016, 1536)


def test_build_video_grid_rejects_empty() -> None:
    with pytest.raises(ValueError):
        build_video_grid([], [])


def _channel(index: int) -> dict:
    return {
        "id": f"UC{index:023d}",
        "title": f"کانال نمونه شماره {index}",
        "url": f"https://www.youtube.com/channel/UC{index:023d}/videos",
        "subscribers": f"{index}K subscribers",
        "videos": f"{index * 10} videos",
        "description": "توضیحات کوتاه کانال",
        "thumbnail": f"https://yt3.example.com/{index}.jpg",
    }


def test_visual_preserves_persian_digit_order_and_rtl_base_direction() -> None:
    rtl = _visual("آموزش ۲۰۲۶", True)
    assert rtl.startswith("۲۰۲۶")
    assert "۶۲۰۲" not in rtl
    mixed = _visual("Top 10 آموزش Python vs Rust", True)
    assert mixed.startswith("Python vs Rust ")
    assert mixed.endswith("Top 10")
    brand = _visual("Arman VPN آموزش نصب", True)
    assert brand.endswith("Arman VPN")
    assert _visual("سلام Hi", False) == "Hi"


def test_build_channel_grid_full_and_partial_pages() -> None:
    avatar = io.BytesIO()
    Image.new("RGB", (200, 200), (30, 120, 200)).save(avatar, format="PNG")
    channels = [_channel(index) for index in range(1, PAGE_SIZE + 1)]
    data = build_channel_grid(channels, [avatar.getvalue(), b"not-an-image", None])
    assert data[:2] == b"\xff\xd8"
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        assert image.size == (1016, 1536)
    partial = build_channel_grid(channels[:3], [])
    with Image.open(io.BytesIO(partial)) as image:
        assert image.size == (1016, 780)
    with pytest.raises(ValueError):
        build_channel_grid([], [])


def test_display_branches_on_raqm_support(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(grid, "_HAS_RAQM", True)
    assert grid._display("آموزش ۲۰۲۶", True) == "آموزش ۲۰۲۶"
    assert grid._layout_kwargs("آموزش ۲۰۲۶", True) == {"direction": "rtl", "language": "fa"}
    assert grid._layout_kwargs("English title", True) == {}
    monkeypatch.setattr(grid, "_HAS_RAQM", False)
    assert grid._display("آموزش ۲۰۲۶", True) == _visual("آموزش ۲۰۲۶", True)
    assert grid._layout_kwargs("آموزش ۲۰۲۶", True) == {}


def test_draw_text_right_aligns_rtl_text() -> None:
    image = Image.new("RGB", (300, 60), (0, 0, 0))
    draw = ImageDraw.Draw(image)
    font, unicode_ok = grid._load_font(True, 20)
    grid._draw_text(draw, 10, 280, 10, "سلام دنیا", font, (255, 255, 255), unicode_ok)
    bbox = image.getbbox()
    assert bbox is not None
    assert bbox[2] > 200
    assert bbox[0] > 100


def test_linux_runners_have_raqm_shaping() -> None:
    if sys.platform.startswith("linux"):
        assert grid._HAS_RAQM
        assert grid._layout_kwargs("سلام", True) == {"direction": "rtl", "language": "fa"}
