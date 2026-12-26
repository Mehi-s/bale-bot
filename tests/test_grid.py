from __future__ import annotations

import io

import pytest
from PIL import Image

from bale_bot.grid import PAGE_SIZE, build_video_grid, format_views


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
