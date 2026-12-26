from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from bale_bot.cache import TTLCache
from bale_bot.http import DownloadResult, FetchError, TooLargeError
from bale_bot.services.errors import ServiceError
from bale_bot.services.github import GithubService, parse_github_input
from bale_bot.services.reader import ReaderService, _decode
from bale_bot.services.search import DDGS_BACKENDS, SearchService
from bale_bot.services.telegram_web import TelegramWebService, parse_channel_input
from bale_bot.services.youtube import (
    INVIDIOUS_AUDIO_LABEL,
    INVIDIOUS_FALLBACK_HOSTS,
    INVIDIOUS_LIST_URL,
    PIPED_FALLBACK_APIS,
    YOUTUBE_CLIENT_ATTEMPTS,
    YoutubeService,
    make_temp_dir,
    normalize_channel_input,
    parse_video_id,
)


class FakeFetcher:
    def __init__(self) -> None:
        self.routes: list[tuple[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.downloads: dict[str, Any] = {}
        self.download_calls: list[dict[str, Any]] = []

    def add(self, pattern: str, body: Any, status: int = 200, headers: dict[str, str] | None = None) -> None:
        if isinstance(body, Exception):
            route: Any = body
        else:
            raw = body if isinstance(body, bytes) else str(body).encode("utf-8")
            raw_headers = {"Content-Type": "text/html; charset=utf-8"}
            if headers:
                raw_headers.update(headers)
            route = (status, raw_headers, raw)
        self.routes.append((pattern, route))

    def _resolve(self, url: str) -> Any:
        for pattern, route in self.routes:
            if pattern.endswith("*"):
                if url.startswith(pattern[:-1]):
                    return route
            elif url == pattern:
                return route
        raise AssertionError(f"unexpected fetch: {url}")

    async def fetch_bytes(
        self,
        url: str,
        *,
        max_bytes: int = 5_000_000,
        headers: dict[str, str] | None = None,
        method: str = "GET",
        params: dict[str, Any] | None = None,
        data: Any = None,
    ) -> tuple[str, int, dict[str, str], bytes]:
        self.calls.append(
            {"url": url, "headers": dict(headers or {}), "max_bytes": max_bytes, "method": method, "data": data}
        )
        route = self._resolve(url)
        if isinstance(route, Exception):
            raise route
        status, response_headers, body = route
        if max_bytes and len(body) > max_bytes:
            raise TooLargeError("too large", status=status)
        return url, status, dict(response_headers), body

    async def fetch_json(self, url: str, *, max_bytes: int = 3_000_000, headers: dict[str, str] | None = None) -> Any:
        _, status, _, body = await self.fetch_bytes(url, max_bytes=max_bytes, headers=headers)
        if status >= 400:
            raise FetchError(f"HTTP {status}", status=status, retryable=status >= 500 or status == 429)
        return json.loads(body.decode("utf-8"))

    async def download_to(
        self,
        url: str,
        dest: Path,
        *,
        max_bytes: int,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> DownloadResult:
        self.download_calls.append(
            {"url": url, "max_bytes": max_bytes, "headers": dict(headers or {}), "timeout": timeout}
        )
        payload = self.downloads.get(url)
        if payload is None:
            raise AssertionError(f"unexpected download: {url}")
        if isinstance(payload, Exception):
            raise payload
        raw = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
        if len(raw) > max_bytes:
            raise TooLargeError("too large")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(raw)
        return DownloadResult(
            url=url,
            path=Path(dest),
            filename=Path(dest).name,
            content_type="application/octet-stream",
            size=len(raw),
        )


def patch_runner(monkeypatch: pytest.MonkeyPatch, *responses: Any) -> list[list[str]]:
    calls: list[list[str]] = []

    async def run(self: YoutubeService, args: list[str], timeout: float = 60) -> tuple[int, str, str]:
        calls.append(list(args))
        item = responses[0] if len(responses) == 1 else responses[min(len(calls) - 1, len(responses) - 1)]
        if callable(item):
            return item(args)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(YoutubeService, "_run", run)
    return calls


def file_runner(*, ext: str = "mp4", size: int = 10, emit: bool = True, code: int = 0, stderr: str = ""):
    def runner(args: list[str]) -> tuple[int, str, str]:
        template = args[args.index("-o") + 1]
        path = Path(template.replace("%(ext)s", ext))
        path.write_bytes(b"x" * size)
        return code, (str(path) + "\n" if emit else ""), stderr

    return runner


# --------------------------------------------------------------------------- youtube helpers


def test_parse_video_id_variants() -> None:
    assert parse_video_id("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert parse_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1") == "dQw4w9WgXcQ"
    assert parse_video_id("https://youtu.be/dQw4w9WgXcQ?si=abc") == "dQw4w9WgXcQ"
    assert parse_video_id("https://m.youtube.com/shorts/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert parse_video_id("https://www.youtube.com/embed/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert parse_video_id("https://www.youtube.com/live/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert parse_video_id("https://vimeo.com/123456") is None
    assert parse_video_id("https://www.youtube.com/watch?v=short") is None
    assert parse_video_id("https://www.youtube.com/@channel") is None
    assert parse_video_id("https://youtu.be/") is None
    assert parse_video_id("") is None


def test_normalize_channel_input_variants() -> None:
    assert normalize_channel_input("@MyChannel") == "https://www.youtube.com/@MyChannel/videos"
    assert normalize_channel_input("My Channel") == "https://www.youtube.com/@MyChannel/videos"
    assert normalize_channel_input("youtube.com/@abc/videos") == "https://www.youtube.com/@abc/videos"
    assert normalize_channel_input("https://www.youtube.com/@abc") == "https://www.youtube.com/@abc/videos"
    assert normalize_channel_input("https://www.youtube.com/@abc/shorts") == "https://www.youtube.com/@abc/shorts"
    assert (
        normalize_channel_input("UCabcdefghijklmnopqrstuv")
        == "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv/videos"
    )
    with pytest.raises(ServiceError, match="نام یا نشانی کانال"):
        normalize_channel_input("   ")
    with pytest.raises(ServiceError, match="فقط نشانی‌های یوتیوب"):
        normalize_channel_input("https://vimeo.com/channel")
    with pytest.raises(ServiceError, match="نام کانال معتبر نیست"):
        normalize_channel_input("@a")
    with pytest.raises(ServiceError, match="نام کانال معتبر نیست"):
        normalize_channel_input("bad$name")


# --------------------------------------------------------------------------- youtube search


async def test_youtube_search_videos_parses_cache_and_errors(make_config, monkeypatch) -> None:
    payload = {
        "entries": [
            {
                "id": "abcdefghijk",
                "title": "  Hello   World ",
                "channel": "Chan",
                "duration": 120,
                "view_count": 1000,
                "thumbnails": [{"url": "https://i.ytimg.com/a.jpg"}, {"url": "https://i.ytimg.com/b.jpg"}],
            },
            {"id": "bad", "title": "skip"},
            {"id": "ABCDEFGHIJK", "title": "", "uploader": "Up", "thumbnails": []},
            "nope",
        ]
    }
    calls = patch_runner(monkeypatch, (0, json.dumps(payload), ""))
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())

    results = await service.search_videos("  hello   world ", limit=5)
    assert len(results) == 2
    first = results[0]
    assert first["id"] == "abcdefghijk"
    assert first["title"] == "Hello World"
    assert first["url"] == "https://www.youtube.com/watch?v=abcdefghijk"
    assert first["channel"] == "Chan"
    assert first["thumbnail"] == "https://i.ytimg.com/b.jpg"
    assert first["duration"] == 120
    assert first["views"] == 1000
    second = results[1]
    assert second["title"] == "بدون عنوان"
    assert second["channel"] == "Up"
    assert second["thumbnail"] == "https://i.ytimg.com/vi/ABCDEFGHIJK/mqdefault.jpg"
    assert "ytsearch5:hello world" in calls[0]
    assert "--flat-playlist" in calls[0]

    again = await service.search_videos("hello world", limit=5)
    assert again == results
    assert len(calls) == 1

    with pytest.raises(ServiceError, match="خیلی کوتاه"):
        await service.search_videos(" a ")


def _configure_failing_fallbacks(
    fetcher: FakeFetcher, *, html_pattern: str | None = None
) -> None:
    if html_pattern:
        fetcher.add(html_pattern, "unavailable", status=503)
    for api in PIPED_FALLBACK_APIS:
        fetcher.add(f"{api}/*", "unavailable", status=502)
    fetcher.add(INVIDIOUS_LIST_URL, *_json_route([]))
    for host in INVIDIOUS_FALLBACK_HOSTS:
        fetcher.add(f"{host}/*", "unavailable", status=502)


def _search_html(videos: list[dict[str, Any]]) -> str:
    data = {"contents": [{"videoRenderer": item} for item in videos]}
    return "<html><script>var ytInitialData = " + json.dumps(data, ensure_ascii=False) + ";</script></html>"


async def test_youtube_search_videos_error_cases(make_config, monkeypatch) -> None:
    patch_runner(monkeypatch, (1, "", "ERROR: Sign in to confirm you're not a bot"))
    fetcher = FakeFetcher()
    _configure_failing_fallbacks(
        fetcher, html_pattern="https://www.youtube.com/results?search_query=query*"
    )
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    with pytest.raises(ServiceError) as exc:
        await service.search_videos("query")
    assert exc.value.code == "bot_check"
    assert exc.value.retryable is True
    assert any("search_query=query" in call["url"] for call in fetcher.calls)

    patch_runner(monkeypatch, (0, "{not json", ""))
    with pytest.raises(ServiceError, match="قابل خواندن نبود"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).search_videos("query")

    patch_runner(monkeypatch, (0, json.dumps({"entries": [{"id": "bad"}]}), ""))
    with pytest.raises(ServiceError, match="نتیجه‌ای برای این جستجو پیدا نشد"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).search_videos("query")


async def test_youtube_search_videos_falls_back_to_html_on_bot_check(make_config, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add(
        "https://www.youtube.com/results?search_query=hello+world*",
        _search_html(
            [
                {
                    "videoId": "OeBkm37F2uI",
                    "title": {"runs": [{"text": "  ویدیوی   نمونه "}]},
                    "ownerText": {"runs": [{"text": " Kouman "}]},
                    "lengthText": {"simpleText": "34:48"},
                    "viewCountText": {"simpleText": "930,507 views"},
                },
                {
                    "videoId": "fJKI-A2xMH0",
                    "title": {"simpleText": "Second"},
                    "longBylineText": {"runs": [{"text": "Chan 2"}]},
                    "lengthText": {"simpleText": "1:02:03"},
                    "viewCountText": {"simpleText": "No views"},
                },
            ]
        ),
    )
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    results = await service.search_videos("hello world", limit=2)
    assert len(results) == 2
    first = results[0]
    assert first["id"] == "OeBkm37F2uI"
    assert first["title"] == "ویدیوی نمونه"
    assert first["channel"] == "Kouman"
    assert first["url"] == "https://www.youtube.com/watch?v=OeBkm37F2uI"
    assert first["duration"] == 34 * 60 + 48
    assert first["views"] == 930_507
    assert first["thumbnail"] == "https://i.ytimg.com/vi/OeBkm37F2uI/mqdefault.jpg"
    second = results[1]
    assert second["duration"] == 3600 + 2 * 60 + 3
    assert second["views"] == 0
    assert second["channel"] == "Chan 2"


async def test_youtube_search_videos_falls_back_to_piped_on_bot_check(make_config, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add("https://www.youtube.com/results?search_query=piped*", "unavailable", status=503)
    fetcher.add(
        f"{PIPED_FALLBACK_APIS[0]}/search?*",
        *_json_route(
            {
                "items": [
                    {
                        "type": "stream",
                        "url": "/watch?v=abc12345678",
                        "title": " Piped Video ",
                        "uploaderName": "Piped Chan",
                        "duration": "95",
                        "views": "1.2K views",
                        "thumbnail": "",
                    },
                    {"type": "channel", "url": "/channel/UC1", "title": "skip"},
                ]
            }
        ),
    )
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    results = await service.search_videos("piped", limit=5)
    assert len(results) == 1
    assert results[0]["id"] == "abc12345678"
    assert results[0]["title"] == "Piped Video"
    assert results[0]["channel"] == "Piped Chan"
    assert results[0]["duration"] == 95
    assert results[0]["views"] == 1200


def test_youtube_friendly_errors(make_config) -> None:
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())
    assert service._friendly_error("Sign in to confirm you're not a bot").code == "bot_check"
    assert "محدودیت سنی" in service._friendly_error("Age-restricted content").message
    assert "خصوصی" in service._friendly_error("ERROR: Private video").message
    assert "در دسترس نیست" in service._friendly_error("ERROR: Video unavailable").message
    assert "معتبر نیست" in service._friendly_error("Unsupported URL").message
    assert "حق نشر" in service._friendly_error("copyright claim").message
    ffmpeg = service._friendly_error("ffmpeg not found")
    assert ffmpeg.code == "ffmpeg"
    assert ffmpeg.retryable is False
    generic = service._friendly_error("something odd")
    assert generic.retryable is True
    requested = service._friendly_error(
        "ERROR: [youtube] dQw4w9WgXcQ: Requested format is not available. Use --list-formats"
    )
    assert requested.retryable is True
    assert "در دسترس نیست" not in requested.message


# --------------------------------------------------------------------------- youtube channels


def _channel_html(channels: list[dict[str, Any]]) -> str:
    data = {"contents": [{"channelRenderer": item} for item in channels]}
    return "<html><body><script>var ytInitialData = " + json.dumps(data, ensure_ascii=False) + ";</script></body></html>"


async def test_youtube_search_channels_parses_initial_data(make_config, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add(
        "https://www.youtube.com/results?search_query=*",
        _channel_html(
            [
                {
                    "channelId": "UC123",
                    "title": {"runs": [{"text": " Tech  Channel "}]},
                    "thumbnail": {"thumbnails": [{"url": "https://yt3/small.jpg"}, {"url": "https://yt3/big.jpg"}]},
                    "descriptionSnippet": {"runs": [{"text": "Desc "}, {"text": "here"}]},
                    "subscriberCountText": {"simpleText": "1K subscribers"},
                    "videoCountText": {"simpleText": "10 videos"},
                },
                {"channelId": "UC123", "title": {"simpleText": "Duplicate"}},
                {"channelId": "UC456", "title": {"simpleText": "Second"}},
            ]
        ),
    )
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    channels = await service.search_channels("tech", limit=8)
    assert [item["id"] for item in channels] == ["UC123", "UC456"]
    first = channels[0]
    assert first["title"] == "Tech Channel"
    assert first["url"] == "https://www.youtube.com/channel/UC123/videos"
    assert first["handle"] == "1K subscribers"
    assert first["description"] == "Desc here"
    assert first["thumbnail"] == "https://yt3/big.jpg"
    assert first["subscribers"] == "1K subscribers"
    assert first["videos"] == "10 videos"
    second = channels[1]
    assert second["title"] == "Second"
    assert second["description"] == ""
    assert second["thumbnail"] == ""
    assert "search_query=tech" in fetcher.calls[0]["url"]

    await service.search_channels("tech", limit=8)
    assert len(fetcher.calls) == 1

    limited = YoutubeService(make_config(), TTLCache(), fetcher)
    assert len(await limited.search_channels("tech", limit=1)) == 1

    with pytest.raises(ServiceError, match="خیلی کوتاه"):
        await service.search_channels("x")


async def test_youtube_search_channels_errors(make_config) -> None:
    fetcher = FakeFetcher()
    fetcher.add("https://www.youtube.com/results?search_query=bad*", "<html>no data</html>")
    fetcher.add("https://www.youtube.com/results?search_query=down*", "error", status=503)
    fetcher.add("https://www.youtube.com/results?search_query=net*", FetchError("ارتباط قطع شد", retryable=True))
    service = YoutubeService(make_config(), TTLCache(), fetcher)

    with pytest.raises(ServiceError, match="نتیجه‌ای برای جستجوی کانال برنگرداند"):
        await service.search_channels("bad")
    with pytest.raises(ServiceError, match="پاسخ مناسبی به جستجوی کانال نداد") as exc:
        await service.search_channels("down")
    assert exc.value.retryable is True
    with pytest.raises(ServiceError, match="جستجوی کانال در یوتیوب ناموفق بود"):
        await service.search_channels("net")


async def test_youtube_channel_recent_and_errors(make_config, monkeypatch) -> None:
    payload = {
        "channel": "My Channel - Videos",
        "entries": [
            {"id": "vid12345678", "title": "First video", "duration": 60, "view_count": 5},
            {"id": "bad"},
        ],
    }
    calls = patch_runner(monkeypatch, (0, json.dumps(payload), ""))
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())
    result = await service.channel_recent("@mychan", limit=5)
    assert result["channel"] == "My Channel"
    assert result["url"] == "https://www.youtube.com/@mychan/videos"
    assert len(result["videos"]) == 1
    video = result["videos"][0]
    assert video["id"] == "vid12345678"
    assert video["title"] == "First video"
    assert video["channel"] == "My Channel"
    assert video["thumbnail"] == "https://i.ytimg.com/vi/vid12345678/mqdefault.jpg"
    assert "https://www.youtube.com/@mychan/videos" in calls[0]

    await service.channel_recent("@mychan", limit=5)
    assert len(calls) == 1

    with pytest.raises(ServiceError, match="نام کانال معتبر نیست"):
        await service.channel_recent("ftp://nope")
    with pytest.raises(ServiceError, match="فقط نشانی‌های یوتیوب"):
        await service.channel_recent("https://vimeo.com/channel")

    patch_runner(monkeypatch, (0, json.dumps({"entries": []}), ""))
    with pytest.raises(ServiceError, match="ویدیوی تازه‌ای در این کانال پیدا نشد"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).channel_recent("@empty")

    patch_runner(monkeypatch, (0, "oops", ""))
    with pytest.raises(ServiceError, match="قابل خواندن نبود"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).channel_recent("@weird")


async def test_youtube_channel_recent_falls_back_to_html_on_bot_check(make_config, monkeypatch) -> None:
    fetcher = FakeFetcher()
    data = {
        "metadata": {"channelMetadataRenderer": {"title": " My Channel "}},
        "contents": [
            {
                "richItemRenderer": {
                    "content": {
                        "videoRenderer": {
                            "videoId": "vid12345678",
                            "title": {"runs": [{"text": " First video "}]},
                            "viewCountText": {"simpleText": "1.2K views"},
                            "thumbnailOverlays": [
                                {"thumbnailOverlayTimeStatusRenderer": {"text": {"simpleText": "12:30"}}}
                            ],
                        }
                    }
                }
            }
        ],
    }
    html = "<html><script>var ytInitialData = " + json.dumps(data, ensure_ascii=False) + ";</script></html>"
    fetcher.add("https://www.youtube.com/@mychan/videos", html)
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    result = await service.channel_recent("@mychan", limit=5)
    assert result["channel"] == "My Channel"
    assert result["url"] == "https://www.youtube.com/@mychan/videos"
    assert len(result["videos"]) == 1
    video = result["videos"][0]
    assert video["id"] == "vid12345678"
    assert video["title"] == "First video"
    assert video["channel"] == "My Channel"
    assert video["duration"] == 750
    assert video["views"] == 1200


async def test_youtube_channel_recent_parses_lockup_view_model(make_config, monkeypatch) -> None:
    fetcher = FakeFetcher()
    data = {
        "metadata": {"channelMetadataRenderer": {"title": "Kouman"}},
        "contents": [
            {
                "richItemRenderer": {
                    "content": {
                        "lockupViewModel": {
                            "contentId": "lockup12345",
                            "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                            "contentImage": {
                                "thumbnailViewModel": {
                                    "image": {
                                        "sources": [
                                            {"url": "https://i.ytimg.com/vi/lockup12345/hq720.jpg", "width": 720, "height": 404}
                                        ]
                                    },
                                    "overlays": [
                                        {
                                            "thumbnailBottomOverlayViewModel": {
                                                "badges": [
                                                    {
                                                        "thumbnailBadgeViewModel": {
                                                            "text": "34:48",
                                                        }
                                                    }
                                                ]
                                            }
                                        }
                                    ],
                                }
                            },
                            "metadata": {
                                "lockupMetadataViewModel": {
                                    "title": {"content": "  شُل کن‌ترین وسایل دنیا  "},
                                    "metadata": {
                                        "contentMetadataViewModel": {
                                            "metadataRows": [
                                                {
                                                    "metadataParts": [
                                                        {
                                                            "text": {"content": "935K"},
                                                            "accessibilityLabel": "935 thousand views",
                                                        },
                                                        {
                                                            "text": {"content": "1d ago"},
                                                            "accessibilityLabel": "1 day ago",
                                                        },
                                                    ]
                                                }
                                            ]
                                        }
                                    },
                                }
                            },
                        }
                    }
                }
            }
        ],
    }
    html = "<html><script>var ytInitialData = " + json.dumps(data, ensure_ascii=False) + ";</script></html>"
    fetcher.add("https://www.youtube.com/@Kouman/videos", html)
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    result = await service.channel_recent("@Kouman", limit=5)
    assert result["channel"] == "Kouman"
    assert len(result["videos"]) == 1
    video = result["videos"][0]
    assert video["id"] == "lockup12345"
    assert video["title"] == "شُل کن‌ترین وسایل دنیا"
    assert video["channel"] == "Kouman"
    assert video["duration"] == 34 * 60 + 48
    assert video["views"] == 935_000
    assert video["thumbnail"] == "https://i.ytimg.com/vi/lockup12345/hq720.jpg"


# --------------------------------------------------------------------------- youtube formats


async def test_youtube_video_formats_estimates_and_caching(make_config, monkeypatch) -> None:
    info = {
        "title": "  Video   Title ",
        "channel": "Ch",
        "duration": 100,
        "formats": [
            {"vcodec": "avc1", "acodec": "none", "height": 1080, "ext": "mp4", "filesize": 5_000_000, "tbr": 800},
            {"vcodec": "avc1", "acodec": "mp4a", "height": 720, "ext": "mp4", "filesize": 2_000_000},
            {"vcodec": "vp9", "acodec": "none", "height": 720, "ext": "webm", "tbr": 900},
            {"vcodec": "vp9", "acodec": "opus", "height": 720, "ext": "webm", "filesize": 3_000_000},
            {"vcodec": "avc1", "acodec": "mp4a", "height": 360, "ext": "mp4", "tbr": 300},
            {"vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128, "filesize": 1_000_000},
            {"vcodec": "none", "acodec": "opus", "ext": "webm", "abr": 160, "filesize": 1_200_000},
            "junk",
        ],
    }
    calls = patch_runner(monkeypatch, (0, json.dumps(info), ""))
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())
    result = await service.video_formats(
        "https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[1080, 720, 480, 1440], max_duration=600
    )
    assert result["id"] == "dQw4w9WgXcQ"
    assert result["url"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert result["title"] == "Video Title"
    assert result["channel"] == "Ch"
    assert result["duration"] == 100
    assert result["thumbnail"] == "https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg"
    options = {item["height"]: item for item in result["video_options"]}
    assert sorted(options) == [720, 1080]
    assert options[1080] == {"height": 1080, "label": "1080p", "estimate_bytes": 6_200_000, "ext": "mp4"}
    assert options[720] == {"height": 720, "label": "720p", "estimate_bytes": 2_000_000, "ext": "mp4"}
    assert result["audio_option"] == {"label": "صوت (M4A)", "estimate_bytes": 1_200_000, "ext": "m4a"}

    await service.video_formats("https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[1080, 720, 480, 1440], max_duration=600)
    assert len(calls) == 1


async def test_youtube_video_formats_audio_estimate_fallback(make_config, monkeypatch) -> None:
    info = {
        "title": "T",
        "duration": 100,
        "formats": [
            {"vcodec": "avc1", "acodec": "none", "height": 720, "ext": "mp4", "filesize": 4_000_000},
            {"vcodec": "none", "acodec": "mp4a", "ext": "m4a", "abr": 128},
        ],
    }
    patch_runner(monkeypatch, (0, json.dumps(info), ""))
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())
    result = await service.video_formats("https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[720], max_duration=600)
    assert result["video_options"][0]["estimate_bytes"] == 5_600_000
    assert result["audio_option"] == {"label": "صوت (M4A)", "estimate_bytes": 1_600_000, "ext": "m4a"}


def _invidious_payload(video_id: str = "dQw4w9WgXcQ") -> dict[str, Any]:
    return {
        "videoId": video_id,
        "title": "  Fallback   Title ",
        "author": "Fallback Chan",
        "lengthSeconds": 100,
        "adaptiveFormats": [
            {
                "type": 'video/mp4; codecs="avc1.64001f"',
                "qualityLabel": "720p",
                "bitrate": "800000",
                "clen": "10000000",
                "url": "https://yt.chocolatemoo53.com/videoplayback/mp4-720",
            },
            {
                "type": 'video/webm; codecs="vp9"',
                "qualityLabel": "1080p",
                "bitrate": "1500000",
                "clen": "19000000",
                "url": "https://yt.chocolatemoo53.com/videoplayback/webm-1080",
            },
            {
                "type": 'audio/mp4; codecs="mp4a.40.2"',
                "bitrate": "128000",
                "clen": "1600000",
                "url": "https://yt.chocolatemoo53.com/videoplayback/m4a-128",
            },
            {
                "type": 'audio/webm; codecs="opus"',
                "bitrate": "160000",
                "clen": "2000000",
                "url": "https://yt.chocolatemoo53.com/videoplayback/opus-160",
            },
        ],
        "formatStreams": [
            {
                "type": 'video/mp4; codecs="avc1.42001E"',
                "qualityLabel": "360p",
                "bitrate": "400000",
                "clen": "5000000",
                "url": "https://yt.chocolatemoo53.com/videoplayback/mp4-360",
            },
        ],
    }


BOT_CHECK_STDERR = "ERROR: Sign in to confirm you're not a bot. Use --cookies-from-browser"


async def test_youtube_video_formats_falls_back_to_invidious_on_bot_check(make_config, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add(INVIDIOUS_LIST_URL, *_json_route([]))
    fetcher.add(
        "https://yt.chocolatemoo53.com/api/v1/videos/dQw4w9WgXcQ?local=true",
        *_json_route(_invidious_payload()),
    )
    calls = patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    result = await service.video_formats(
        "https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[1080, 720, 480, 360], max_duration=600
    )
    assert result["id"] == "dQw4w9WgXcQ"
    assert result["title"] == "Fallback Title"
    assert result["channel"] == "Fallback Chan"
    assert result["duration"] == 100
    options = {item["height"]: item for item in result["video_options"]}
    assert sorted(options) == [360, 720, 1080]
    assert options[1080] == {"height": 1080, "label": "1080p", "estimate_bytes": 20_600_000, "ext": "mp4"}
    assert options[720] == {"height": 720, "label": "720p", "estimate_bytes": 11_600_000, "ext": "mp4"}
    assert options[360] == {"height": 360, "label": "360p", "estimate_bytes": 5_000_000, "ext": "mp4"}
    assert result["audio_option"] == {"label": INVIDIOUS_AUDIO_LABEL, "estimate_bytes": 1_600_000, "ext": "m4a"}
    assert len(calls) == len(YOUTUBE_CLIENT_ATTEMPTS)
    assert any(
        call["url"] == "https://yt.chocolatemoo53.com/api/v1/videos/dQw4w9WgXcQ?local=true"
        for call in fetcher.calls
    )


def _piped_stream_payload(*, with_audio: bool = True) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": " Piped   Title ",
        "uploader": " Piped Chan ",
        "duration": 100,
        "livestream": False,
        "videoStreams": [
            {
                "url": "https://proxy.piped.example/videoplayback/muxed-360",
                "format": "MPEG_4",
                "quality": "360p",
                "mimeType": "video/mp4",
                "videoOnly": False,
                "bitrate": 0,
                "height": 0,
                "contentLength": "5000000",
            },
            {
                "url": "https://proxy.piped.example/videoplayback/video-720",
                "format": "MP4",
                "quality": "720p",
                "mimeType": "video/mp4",
                "videoOnly": True,
                "bitrate": "800000",
                "height": 720,
                "contentLength": "10000000",
            },
            {
                "url": "https://proxy.piped.example/videoplayback/lbry",
                "format": "MP4",
                "quality": "LBRY",
                "mimeType": "video/mp4",
                "videoOnly": False,
                "bitrate": 0,
                "height": 0,
                "contentLength": -1,
            },
        ],
    }
    if with_audio:
        payload["audioStreams"] = [
            {
                "url": "https://proxy.piped.example/videoplayback/m4a-128",
                "format": "M4A",
                "quality": "128 kbps",
                "mimeType": "audio/mp4",
                "bitrate": 128000,
                "contentLength": "1600000",
            }
        ]
    return payload


async def test_youtube_video_formats_falls_back_to_piped_when_invidious_unavailable(
    make_config, monkeypatch
) -> None:
    fetcher = FakeFetcher()
    fetcher.add(INVIDIOUS_LIST_URL, *_json_route([]))
    for host in INVIDIOUS_FALLBACK_HOSTS:
        fetcher.add(f"{host}/api/v1/videos/dQw4w9WgXcQ?local=true", "{}", status=502)
    fetcher.add(
        f"{PIPED_FALLBACK_APIS[0]}/streams/dQw4w9WgXcQ", *_json_route(_piped_stream_payload())
    )
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    result = await service.video_formats(
        "https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[360, 480, 720], max_duration=600
    )
    assert result["title"] == "Piped Title"
    assert result["channel"] == "Piped Chan"
    assert result["duration"] == 100
    options = {item["height"]: item for item in result["video_options"]}
    assert sorted(options) == [360, 720]
    assert options[360]["estimate_bytes"] == 5_000_000
    assert options[720]["estimate_bytes"] == 11_600_000
    assert result["audio_option"] == {
        "label": INVIDIOUS_AUDIO_LABEL,
        "estimate_bytes": 1_600_000,
        "ext": "m4a",
    }


async def test_youtube_video_formats_keeps_bot_check_when_invidious_unavailable(make_config, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add(INVIDIOUS_LIST_URL, *_json_route([]))
    for host in INVIDIOUS_FALLBACK_HOSTS:
        fetcher.add(f"{host}/api/v1/videos/dQw4w9WgXcQ?local=true", "{}", status=502)
    for api in PIPED_FALLBACK_APIS:
        fetcher.add(f"{api}/streams/dQw4w9WgXcQ", "{}", status=502)
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    with pytest.raises(ServiceError, match="بررسی ربات") as exc:
        await service.video_formats("https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[720], max_duration=600)
    assert exc.value.code == "bot_check" and exc.value.retryable is True
    assert len(fetcher.calls) >= len(INVIDIOUS_FALLBACK_HOSTS)
    assert any(call["url"].startswith(PIPED_FALLBACK_APIS[0] + "/streams/") for call in fetcher.calls)


async def test_youtube_download_falls_back_to_invidious_streams(make_config, tmp_path: Path, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add(INVIDIOUS_LIST_URL, *_json_route([]))
    fetcher.add(
        "https://yt.chocolatemoo53.com/api/v1/videos/dQw4w9WgXcQ?local=true",
        *_json_route(_invidious_payload()),
    )
    fetcher.downloads["https://yt.chocolatemoo53.com/videoplayback/mp4-720"] = b"VIDEO" * 1000
    fetcher.downloads["https://yt.chocolatemoo53.com/videoplayback/m4a-128"] = b"AUDIO" * 500
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    ffmpeg_calls: list[list[str]] = []

    async def fake_ffmpeg(self: YoutubeService, args: list[str], timeout: float = 240) -> None:
        ffmpeg_calls.append(list(args))
        Path(args[-1]).write_bytes(Path(args[1]).read_bytes() + Path(args[3]).read_bytes())

    monkeypatch.setattr(YoutubeService, "_run_ffmpeg", fake_ffmpeg)
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    work = tmp_path / "inv-video"
    result = await service.download(
        "https://youtu.be/dQw4w9WgXcQ", work, height=720, audio=False, max_bytes=20_000_000
    )
    assert result["kind"] == "video" and result["ext"] == "mp4"
    assert result["path"] == work / "dQw4w9WgXcQ.mp4"
    assert result["size"] == 7500
    assert sorted(path.name for path in work.iterdir()) == ["dQw4w9WgXcQ.mp4"]
    assert len(ffmpeg_calls) == 1
    ffmpeg_args = ffmpeg_calls[0]
    assert ffmpeg_args[ffmpeg_args.index("-c:v") + 1] == "copy"
    assert ffmpeg_args[ffmpeg_args.index("-c:a") + 1] == "copy"
    assert [call["url"] for call in fetcher.download_calls] == [
        "https://yt.chocolatemoo53.com/videoplayback/mp4-720",
        "https://yt.chocolatemoo53.com/videoplayback/m4a-128",
    ]
    assert all(call["timeout"] == 600 for call in fetcher.download_calls)


async def test_youtube_download_falls_back_to_piped_streams(make_config, tmp_path: Path, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add(INVIDIOUS_LIST_URL, *_json_route([]))
    for host in INVIDIOUS_FALLBACK_HOSTS:
        fetcher.add(f"{host}/api/v1/videos/dQw4w9WgXcQ?local=true", "{}", status=502)
    fetcher.add(
        f"{PIPED_FALLBACK_APIS[0]}/streams/dQw4w9WgXcQ", *_json_route(_piped_stream_payload())
    )
    fetcher.downloads["https://proxy.piped.example/videoplayback/video-720"] = b"VIDEO" * 1000
    fetcher.downloads["https://proxy.piped.example/videoplayback/m4a-128"] = b"AUDIO" * 500
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    ffmpeg_calls: list[list[str]] = []

    async def fake_ffmpeg(self: YoutubeService, args: list[str], timeout: float = 240) -> None:
        ffmpeg_calls.append(list(args))
        Path(args[-1]).write_bytes(Path(args[1]).read_bytes() + Path(args[3]).read_bytes())

    monkeypatch.setattr(YoutubeService, "_run_ffmpeg", fake_ffmpeg)
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    work = tmp_path / "piped-video"
    result = await service.download(
        "https://youtu.be/dQw4w9WgXcQ", work, height=720, audio=False, max_bytes=20_000_000
    )
    assert result["kind"] == "video" and result["ext"] == "mp4"
    assert result["path"] == work / "dQw4w9WgXcQ.mp4"
    assert result["size"] == 7500
    assert len(ffmpeg_calls) == 1
    assert [call["url"] for call in fetcher.download_calls] == [
        "https://proxy.piped.example/videoplayback/video-720",
        "https://proxy.piped.example/videoplayback/m4a-128",
    ]


async def test_youtube_download_piped_audio_extracted_from_muxed_stream(
    make_config, tmp_path: Path, monkeypatch
) -> None:
    fetcher = FakeFetcher()
    fetcher.add(INVIDIOUS_LIST_URL, *_json_route([]))
    for host in INVIDIOUS_FALLBACK_HOSTS:
        fetcher.add(f"{host}/api/v1/videos/dQw4w9WgXcQ?local=true", "{}", status=502)
    fetcher.add(
        f"{PIPED_FALLBACK_APIS[0]}/streams/dQw4w9WgXcQ",
        *_json_route(_piped_stream_payload(with_audio=False)),
    )
    fetcher.downloads["https://proxy.piped.example/videoplayback/muxed-360"] = b"MUXED" * 100
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))
    ffmpeg_calls: list[list[str]] = []

    async def fake_ffmpeg(self: YoutubeService, args: list[str], timeout: float = 240) -> None:
        ffmpeg_calls.append(list(args))
        Path(args[-1]).write_bytes(b"EXTRACTED")

    monkeypatch.setattr(YoutubeService, "_run_ffmpeg", fake_ffmpeg)
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    work = tmp_path / "piped-audio"
    result = await service.download(
        "https://youtu.be/dQw4w9WgXcQ", work, audio=True, max_bytes=20_000_000
    )
    assert result["kind"] == "audio" and result["ext"] == "m4a"
    assert result["path"] == work / "dQw4w9WgXcQ.m4a"
    assert result["size"] == 9
    assert len(ffmpeg_calls) == 1
    assert "-vn" in ffmpeg_calls[0]
    assert [path.name for path in work.iterdir()] == ["dQw4w9WgXcQ.m4a"]


async def test_youtube_download_invidious_audio_direct_m4a(make_config, tmp_path: Path, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add(INVIDIOUS_LIST_URL, *_json_route([]))
    fetcher.add(
        "https://yt.chocolatemoo53.com/api/v1/videos/dQw4w9WgXcQ?local=true",
        *_json_route(_invidious_payload()),
    )
    fetcher.downloads["https://yt.chocolatemoo53.com/videoplayback/m4a-128"] = b"AUDIO" * 500
    patch_runner(monkeypatch, (1, "", BOT_CHECK_STDERR))

    async def fail_ffmpeg(self: YoutubeService, args: list[str], timeout: float = 240) -> None:
        raise AssertionError("ffmpeg should not run for direct m4a")

    monkeypatch.setattr(YoutubeService, "_run_ffmpeg", fail_ffmpeg)
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    work = tmp_path / "inv-audio"
    result = await service.download("dQw4w9WgXcQ", work, audio=True, max_bytes=20_000_000)
    assert result["kind"] == "audio" and result["ext"] == "m4a"
    assert result["path"] == work / "dQw4w9WgXcQ.m4a"
    assert result["size"] == 2500
    assert [path.name for path in work.iterdir()] == ["dQw4w9WgXcQ.m4a"]
    assert [call["url"] for call in fetcher.download_calls] == [
        "https://yt.chocolatemoo53.com/videoplayback/m4a-128"
    ]


async def test_youtube_video_formats_validation_errors(make_config, monkeypatch) -> None:
    with pytest.raises(ServiceError, match="نشانی ویدیو معتبر نیست"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).video_formats(
            "https://vimeo.com/1", allowed_qualities=[720], max_duration=600
        )

    patch_runner(monkeypatch, (0, json.dumps({"is_live": True, "duration": 10, "formats": []}), ""))
    with pytest.raises(ServiceError, match="ویدیوهای زنده"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).video_formats(
            "https://youtu.be/aaaaaaaaaaa", allowed_qualities=[720], max_duration=600
        )

    patch_runner(monkeypatch, (0, json.dumps({"duration": 0, "formats": []}), ""))
    with pytest.raises(ServiceError, match="مدت این ویدیو نامشخص"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).video_formats(
            "https://youtu.be/bbbbbbbbbbb", allowed_qualities=[720], max_duration=600
        )

    patch_runner(monkeypatch, (0, json.dumps({"duration": 1200, "formats": []}), ""))
    with pytest.raises(ServiceError, match="از سقف مجاز بیشتر است"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).video_formats(
            "https://youtu.be/ccccccccccc", allowed_qualities=[720], max_duration=600
        )

    patch_runner(monkeypatch, (1, "", "ERROR: Video unavailable"))
    with pytest.raises(ServiceError, match="در دسترس نیست"):
        await YoutubeService(make_config(), TTLCache(), FakeFetcher()).video_formats(
            "https://youtu.be/ddddddddddd", allowed_qualities=[720], max_duration=600
        )


# --------------------------------------------------------------------------- youtube download


async def test_youtube_download_video_audio_and_limits(make_config, tmp_path: Path, monkeypatch) -> None:
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())

    calls = patch_runner(monkeypatch, file_runner(ext="mp4", size=10))
    dest = tmp_path / "video"
    result = await service.download("https://youtu.be/dQw4w9WgXcQ", dest, height=480, audio=False, max_bytes=100)
    assert result["size"] == 10
    assert result["kind"] == "video"
    assert result["ext"] == "mp4"
    assert result["path"].exists()
    args = calls[0]
    assert "--no-playlist" in args
    assert "--merge-output-format" in args
    format_arg = args[args.index("-f") + 1]
    assert "bestvideo[height<=480]" in format_arg
    assert args[-1] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    calls = patch_runner(monkeypatch, file_runner(ext="m4a", size=8))
    dest_audio = tmp_path / "audio"
    result = await service.download("dQw4w9WgXcQ", dest_audio, audio=True, max_bytes=100)
    assert result["kind"] == "audio"
    assert result["ext"] == "m4a"
    args = calls[0]
    assert "--extract-audio" in args
    assert "bestaudio[ext=m4a]/bestaudio" in args[args.index("-f") + 1]

    patch_runner(monkeypatch, file_runner(ext="mp4", size=10))
    dest_big = tmp_path / "big"
    with pytest.raises(ServiceError, match="بیشتر است"):
        await service.download("dQw4w9WgXcQ", dest_big, height=720, audio=False, max_bytes=5)
    assert list(dest_big.glob("*")) == []

    patch_runner(monkeypatch, file_runner(ext="mp4", size=10, emit=False))
    dest_glob = tmp_path / "glob"
    result = await service.download("dQw4w9WgXcQ", dest_glob, height=720, audio=False, max_bytes=100)
    assert result["size"] == 10

    patch_runner(monkeypatch, (0, "", ""))
    with pytest.raises(ServiceError, match="فایل خروجی ویدیو ساخته نشد"):
        await service.download("dQw4w9WgXcQ", tmp_path / "empty", height=720, audio=False, max_bytes=100)

    patch_runner(monkeypatch, (1, "", "ERROR: Private video"))
    with pytest.raises(ServiceError, match="خصوصی"):
        await service.download("dQw4w9WgXcQ", tmp_path / "private", height=720, audio=False, max_bytes=100)

    with pytest.raises(ServiceError, match="نشانی ویدیو معتبر نیست"):
        await service.download("https://example.com/x", tmp_path / "bad", audio=False, max_bytes=100)


async def test_youtube_client_fallback_recovers_from_bot_check(make_config, monkeypatch) -> None:
    info = {
        "title": "Recovered",
        "channel": "Ch",
        "duration": 60,
        "formats": [{"vcodec": "avc1", "acodec": "mp4a", "height": 720, "ext": "mp4", "filesize": 1_000_000}],
    }
    calls: list[list[str]] = []

    async def run(self: YoutubeService, args: list[str], timeout: float = 60) -> tuple[int, str, str]:
        calls.append(list(args))
        if len(calls) == 1:
            return 1, "", "ERROR: Sign in to confirm you're not a bot. Use --cookies-from-browser"
        return 0, json.dumps(info), ""

    monkeypatch.setattr(YoutubeService, "_run", run)
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())
    result = await service.video_formats("https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[720], max_duration=600)
    assert result["title"] == "Recovered"
    assert len(calls) == 2
    assert calls[0].count("--extractor-args") == 0
    assert "youtube:player_client=android_vr" in calls[1]


async def test_youtube_client_fallback_recovers_from_requested_format_error(make_config, monkeypatch) -> None:
    info = {
        "title": "Recovered Format",
        "channel": "Ch",
        "duration": 60,
        "formats": [{"vcodec": "avc1", "acodec": "mp4a", "height": 720, "ext": "mp4", "filesize": 1_000_000}],
    }
    calls: list[list[str]] = []

    async def run(self: YoutubeService, args: list[str], timeout: float = 60) -> tuple[int, str, str]:
        calls.append(list(args))
        if len(calls) == 1:
            return 1, "", "ERROR: [youtube] dQw4w9WgXcQ: Requested format is not available. Use --list-formats"
        return 0, json.dumps(info), ""

    monkeypatch.setattr(YoutubeService, "_run", run)
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())
    result = await service.video_formats("https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[720], max_duration=600)
    assert result["title"] == "Recovered Format"
    assert len(calls) == 2
    assert "youtube:player_client=android_vr" in calls[1]


async def test_youtube_client_fallback_exhausts_and_raises_bot_check(make_config, monkeypatch) -> None:
    calls: list[list[str]] = []

    async def run(self: YoutubeService, args: list[str], timeout: float = 60) -> tuple[int, str, str]:
        calls.append(list(args))
        return 1, "", "ERROR: Sign in to confirm you're not a bot"

    monkeypatch.setattr(YoutubeService, "_run", run)
    fetcher = FakeFetcher()
    _configure_failing_fallbacks(fetcher)
    service = YoutubeService(make_config(), TTLCache(), fetcher)
    with pytest.raises(ServiceError, match="بررسی ربات") as exc:
        await service.video_formats("https://youtu.be/dQw4w9WgXcQ", allowed_qualities=[720], max_duration=600)
    assert exc.value.code == "bot_check" and exc.value.retryable is True
    assert len(calls) == len(YOUTUBE_CLIENT_ATTEMPTS)
    assert calls[0].count("--extractor-args") == 0
    assert "youtube:player_client=android_vr" in calls[1]


async def test_youtube_client_fallback_stops_on_permanent_error(make_config, tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []

    async def run(self: YoutubeService, args: list[str], timeout: float = 60) -> tuple[int, str, str]:
        calls.append(list(args))
        return 1, "", "ERROR: Private video. Sign in if you've been granted access"

    monkeypatch.setattr(YoutubeService, "_run", run)
    service = YoutubeService(make_config(), TTLCache(), FakeFetcher())
    with pytest.raises(ServiceError, match="خصوصی"):
        await service.download("https://youtu.be/dQw4w9WgXcQ", tmp_path / "private", height=720, audio=False, max_bytes=10)
    assert len(calls) == 1


def test_youtube_make_temp_dir(tmp_path: Path) -> None:
    created = make_temp_dir(tmp_path / "root", "job-")
    assert created.is_dir()
    assert created.parent == tmp_path / "root"
    assert created.name.startswith("job-")


# --------------------------------------------------------------------------- telegram web


def test_telegram_parse_channel_input() -> None:
    assert parse_channel_input("@mychan") == ("mychan", None)
    assert parse_channel_input("mychan") == ("mychan", None)
    assert parse_channel_input("https://t.me/mychan") == ("mychan", None)
    assert parse_channel_input("http://t.me/s/mychan/") == ("mychan", None)
    assert parse_channel_input("t.me/mychan") == ("mychan", None)
    assert parse_channel_input("https://t.me/mychan/55") == ("mychan", 55)
    assert parse_channel_input("https://t.me/s/mychan/77?single") == ("mychan", 77)
    with pytest.raises(ServiceError, match="نام کاربری کانال عمومی تلگرام"):
        parse_channel_input("@ab")
    with pytest.raises(ServiceError, match="نام کاربری کانال عمومی تلگرام"):
        parse_channel_input("1badname")
    with pytest.raises(ServiceError, match="نام کاربری کانال عمومی تلگرام"):
        parse_channel_input("@bad-name")
    with pytest.raises(ServiceError, match="نام کاربری کانال عمومی تلگرام"):
        parse_channel_input("")


TG_HTML = """
<html><body>
<div class="tgme_channel_info_header_title">My <b>Chan</b></div>
<div class="tgme_widget_message" data-post="mychan/10">
  <div class="tgme_widget_message_text">Line1<br>Line2&nbsp;end</div>
  <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example/p1.jpg')"></a>
  <time datetime="2026-01-01T10:00:00+00:00"></time>
</div>
<div class="tgme_widget_message" data-post="mychan/11">
  <video class="tgme_widget_message_video" src="https://cdn.example/v.mp4"></video>
  <div class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn.example/poster.jpg')"></div>
  <time datetime="2026-01-01T11:00:00+00:00"></time>
</div>
<div class="tgme_widget_message" data-post="mychan/12"><div class="tgme_widget_message_text"></div></div>
<div class="tgme_widget_message" data-post="mychan/abc"><div class="tgme_widget_message_text">bad</div></div>
<div class="tgme_widget_message" data-post="mychan/13"><div class="tgme_widget_message_text">Only text</div></div>
</body></html>
"""


async def test_telegram_recent_posts_parsing_and_limit() -> None:
    fetcher = FakeFetcher()
    fetcher.add("https://t.me/s/mychan?before=10", TG_HTML)
    fetcher.add("https://t.me/s/mychan", TG_HTML)
    service = TelegramWebService(TTLCache(), fetcher)

    from_link = await service.recent_posts("https://t.me/mychan/10", limit=8)
    assert from_link["username"] == "mychan"
    assert from_link["title"] == "My Chan"
    assert from_link["url"] == "https://t.me/s/mychan?before=10"
    assert [post["id"] for post in from_link["posts"]] == ["13", "11", "10"]
    newest, video_post, photo_post = from_link["posts"]
    assert newest["text"] == "Only text"
    assert newest["url"] == "https://t.me/mychan/13"
    assert newest["media"] == []
    assert video_post["date"] == "2026-01-01T11:00:00+00:00"
    assert video_post["media"] == [
        {"type": "video", "url": "https://cdn.example/v.mp4"},
        {"type": "poster", "url": "https://cdn.example/poster.jpg"},
    ]
    assert photo_post["text"] == "Line1\nLine2 end"
    assert photo_post["date"] == "2026-01-01T10:00:00+00:00"
    assert photo_post["media"] == [{"type": "photo", "url": "https://cdn.example/p1.jpg"}]

    limited = await service.recent_posts("@mychan", limit=2)
    assert [post["id"] for post in limited["posts"]] == ["13", "11"]
    assert limited["url"] == "https://t.me/s/mychan"
    await service.recent_posts("@mychan", limit=2)
    assert len(fetcher.calls) == 2


async def test_telegram_recent_posts_errors() -> None:
    fetcher = FakeFetcher()
    fetcher.add("https://t.me/s/missing", "nope", status=404)
    fetcher.add("https://t.me/s/broken", "oops", status=500)
    fetcher.add("https://t.me/s/neterr", FetchError("ارتباط قطع شد", retryable=True))
    fetcher.add("https://t.me/s/huge", TooLargeError("too big"))
    fetcher.add("https://t.me/s/empty", "<html><body></body></html>")
    service = TelegramWebService(TTLCache(), fetcher)

    with pytest.raises(ServiceError, match="کانال عمومی پیدا نشد"):
        await service.recent_posts("@missing")
    with pytest.raises(ServiceError, match="تلگرام خطای 500") as exc:
        await service.recent_posts("@broken")
    assert exc.value.retryable is True
    with pytest.raises(ServiceError, match="ارتباط قطع شد"):
        await service.recent_posts("@neterr")
    with pytest.raises(ServiceError, match="حجم صفحه کانال"):
        await service.recent_posts("@huge")
    with pytest.raises(ServiceError, match="قابل نمایشی در این کانال پیدا نشد"):
        await service.recent_posts("@empty")


# --------------------------------------------------------------------------- github


def _json_route(body: Any, status: int = 200) -> tuple[str, int, dict[str, str]]:
    return (json.dumps(body, ensure_ascii=False), status, {"Content-Type": "application/json"})


async def test_github_search_repositories_and_headers(make_config) -> None:
    items = {
        "items": [
            {
                "full_name": "Mehi-s/bale-internet-helper",
                "description": "  Helper\n repo ",
                "stargazers_count": 12,
                "language": "Python",
                "html_url": "https://github.com/Mehi-s/bale-internet-helper",
                "default_branch": "main",
                "pushed_at": "2026-01-01T00:00:00Z",
            },
            {"full_name": "bad/name/extra", "description": "skip"},
            {"full_name": "owner/repo", "stargazers_count": None},
        ]
    }
    fetcher = FakeFetcher()
    fetcher.add("https://api.github.com/search/repositories*", *_json_route(items))
    service = GithubService(make_config(github_token="ghp_secret"), TTLCache(), fetcher)
    results = await service.search_repositories("bale  bot", limit=5)
    assert len(results) == 2
    assert results[0] == {
        "full_name": "Mehi-s/bale-internet-helper",
        "description": "Helper repo",
        "stars": 12,
        "language": "Python",
        "url": "https://github.com/Mehi-s/bale-internet-helper",
        "branch": "main",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    second = results[1]
    assert second["full_name"] == "owner/repo"
    assert second["description"] == ""
    assert second["stars"] == 0
    assert second["language"] == "نامشخص"
    assert second["url"] == "https://github.com/owner/repo"
    assert second["branch"] == "main"
    assert second["updated_at"] == ""
    url = fetcher.calls[0]["url"]
    assert "q=bale+bot" in url
    assert "sort=stars" in url
    assert "order=desc" in url
    assert "per_page=5" in url
    headers = fetcher.calls[0]["headers"]
    assert headers["Authorization"] == "Bearer ghp_secret"
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert headers["User-Agent"] == "bale-hub-bot"

    await service.search_repositories("bale bot", limit=5)
    assert len(fetcher.calls) == 1

    anonymous_fetcher = FakeFetcher()
    anonymous_fetcher.add("https://api.github.com/search/repositories*", *_json_route(items))
    anonymous = GithubService(make_config(), TTLCache(), anonymous_fetcher)
    await anonymous.search_repositories("bale bot", limit=5)
    assert "Authorization" not in anonymous_fetcher.calls[0]["headers"]

    with pytest.raises(ServiceError, match="خیلی کوتاه"):
        await anonymous.search_repositories("a")

    empty_fetcher = FakeFetcher()
    empty_fetcher.add("https://api.github.com/search/repositories*", *_json_route({"items": []}))
    empty = GithubService(make_config(), TTLCache(), empty_fetcher)
    with pytest.raises(ServiceError, match="مخزنی با این مشخصات پیدا نشد"):
        await empty.search_repositories("nothing")


async def test_github_repo_info_and_validation(make_config) -> None:
    fetcher = FakeFetcher()
    fetcher.add(
        "https://api.github.com/repos/owner/repo",
        *_json_route(
            {
                "full_name": "owner/repo",
                "description": "  Some\n repo ",
                "stargazers_count": 7,
                "forks_count": 2,
                "open_issues_count": 3,
                "language": "Python",
                "license": {"spdx_id": "MIT"},
                "default_branch": "dev",
                "size": 123,
                "pushed_at": "2026-02-02T00:00:00Z",
                "html_url": "https://github.com/owner/repo",
            }
        ),
    )
    fetcher.add(
        "https://api.github.com/repos/owner/min",
        *_json_route({"license": None, "description": None}),
    )
    service = GithubService(make_config(), TTLCache(), fetcher)
    info = await service.repo_info("  owner/repo/  ")
    assert info == {
        "full_name": "owner/repo",
        "description": "Some repo",
        "stars": 7,
        "forks": 2,
        "issues": 3,
        "language": "Python",
        "license": "MIT",
        "branch": "dev",
        "size_kb": 123,
        "updated_at": "2026-02-02T00:00:00Z",
        "url": "https://github.com/owner/repo",
    }
    await service.repo_info("owner/repo")
    assert len([call for call in fetcher.calls if call["url"].endswith("/repos/owner/repo")]) == 1

    minimal = await service.repo_info("owner/min")
    assert minimal["full_name"] == "owner/min"
    assert minimal["description"] == "بدون توضیح"
    assert minimal["license"] == "نامشخص"
    assert minimal["branch"] == "main"
    assert minimal["url"] == "https://github.com/owner/min"
    assert minimal["stars"] == 0

    for bad in ("nope", "../etc", "owner/..", "owner/repo?x=1", "owner/repo/extra"):
        with pytest.raises(ServiceError, match="نام مخزن باید به شکل owner/repo باشد"):
            await service.repo_info(bad)


async def test_github_list_dir_and_path_safety(make_config) -> None:
    fetcher = FakeFetcher()
    fetcher.add(
        "https://api.github.com/repos/owner/repo/contents/src",
        *_json_route(
            [
                {
                    "name": "app.py",
                    "type": "file",
                    "path": "src/app.py",
                    "size": 100,
                    "download_url": "https://raw.example/app.py",
                },
                {"name": "sub", "type": "dir", "path": "src/sub", "size": 0, "download_url": None},
                "junk",
                {"name": "no-types"},
            ]
        ),
    )
    fetcher.add(
        "https://api.github.com/repos/owner/repo/contents/",
        *_json_route([{"name": "README.md", "type": "file", "path": "README.md", "size": 5}]),
    )
    fetcher.add(
        "https://api.github.com/repos/owner/single/contents/README.md",
        *_json_route({"name": "README.md", "type": "file", "path": "README.md", "size": 5, "download_url": "x"}),
    )
    fetcher.add("https://api.github.com/repos/owner/odd/contents/*", *_json_route("oops"))
    service = GithubService(make_config(), TTLCache(), fetcher)

    entries = await service.list_dir("owner/repo", "/src/")
    assert len(entries) == 3
    assert entries[0] == {
        "name": "app.py",
        "type": "file",
        "path": "src/app.py",
        "size": 100,
        "download_url": "https://raw.example/app.py",
    }
    assert entries[1]["type"] == "dir"
    assert entries[2] == {"name": "no-types", "type": "file", "path": "", "size": 0, "download_url": None}

    root = await service.list_dir("owner/repo")
    assert [entry["name"] for entry in root] == ["README.md"]
    assert fetcher.calls[-1]["url"] == "https://api.github.com/repos/owner/repo/contents/"

    single = await service.list_dir("owner/single", "README.md")
    assert len(single) == 1
    assert single[0]["download_url"] == "x"

    with pytest.raises(ServiceError, match="فهرست پوشه مخزن قابل خواندن نبود"):
        await service.list_dir("owner/odd")

    for bad_path in ("../secret", "a/../b", "a\\b"):
        with pytest.raises(ServiceError, match="مسیر داخل مخزن معتبر نیست"):
            await service.list_dir("owner/repo", bad_path)


async def test_github_releases_and_archive_url(make_config) -> None:
    fetcher = FakeFetcher()
    fetcher.add(
        "https://api.github.com/repos/owner/repo/releases?per_page=6",
        *_json_route(
            [
                {
                    "tag_name": "v1.0",
                    "name": "Version 1",
                    "prerelease": False,
                    "published_at": "2026-01-01T00:00:00Z",
                    "body": " Notes\n here ",
                    "assets": [
                        {
                            "id": 5,
                            "name": "app.zip",
                            "size": 10,
                            "browser_download_url": "https://github.com/owner/repo/releases/download/v1.0/app.zip",
                            "content_type": "application/zip",
                        }
                    ],
                },
                {"tag_name": "v0.9", "assets": [{"name": "empty"}] * 13},
                "junk",
            ]
        ),
    )
    fetcher.add("https://api.github.com/repos/owner/nolist/releases?per_page=6", *_json_route({"message": "x"}))
    service = GithubService(make_config(), TTLCache(), fetcher)
    releases = await service.list_releases("owner/repo", limit=6)
    assert len(releases) == 2
    first = releases[0]
    assert first["tag"] == "v1.0"
    assert first["name"] == "Version 1"
    assert first["prerelease"] is False
    assert first["published_at"] == "2026-01-01T00:00:00Z"
    assert first["body"] == "Notes here"
    assert first["assets"] == [
        {
            "id": 5,
            "name": "app.zip",
            "size": 10,
            "download_url": "https://github.com/owner/repo/releases/download/v1.0/app.zip",
            "content_type": "application/zip",
        }
    ]
    second = releases[1]
    assert second["tag"] == "v0.9"
    assert second["name"] == "v0.9"
    assert second["body"] == ""
    assert len(second["assets"]) == 12
    assert second["assets"][0] == {"id": 0, "name": "empty", "size": 0, "download_url": "", "content_type": ""}
    assert await service.list_releases("owner/nolist", limit=6) == []


async def test_github_archive_and_downloads(make_config, tmp_path: Path) -> None:
    repo_json = {"full_name": "owner/repo", "default_branch": "dev", "html_url": "https://github.com/owner/repo"}
    releases = [
        {
            "tag_name": "v2.0",
            "assets": [
                {
                    "id": 1,
                    "name": "app.zip",
                    "size": 4,
                    "browser_download_url": "https://github.com/owner/repo/releases/download/v2.0/app.zip",
                },
                {
                    "id": 2,
                    "name": "my app (1).zip",
                    "size": 1,
                    "browser_download_url": "https://github.com/owner/repo/releases/download/v2.0/weird.zip",
                },
                {
                    "id": 3,
                    "name": "huge.bin",
                    "size": 999,
                    "browser_download_url": "https://github.com/owner/repo/releases/download/v2.0/huge.bin",
                },
            ],
        }
    ]
    codeload = "https://codeload.github.com/owner/repo/zip/refs/heads/dev"
    asset_url = "https://github.com/owner/repo/releases/download/v2.0/app.zip"
    weird_url = "https://github.com/owner/repo/releases/download/v2.0/weird.zip"
    huge_url = "https://github.com/owner/repo/releases/download/v2.0/huge.bin"

    fetcher = FakeFetcher()
    fetcher.add("https://api.github.com/repos/owner/repo", *_json_route(repo_json))
    fetcher.add("https://api.github.com/repos/owner/repo/releases?per_page=10", *_json_route(releases))
    fetcher.downloads[codeload] = b"PK\x03\x04zipdata"
    fetcher.downloads[asset_url] = b"data"
    fetcher.downloads[weird_url] = b"x"
    fetcher.downloads[huge_url] = b"x" * 50
    service = GithubService(make_config(), TTLCache(), fetcher)

    assert await service.archive_url("owner/repo") == codeload
    assert (
        await service.archive_url("owner/repo", "release-1")
        == "https://codeload.github.com/owner/repo/zip/refs/heads/release-1"
    )
    with pytest.raises(ServiceError, match="نام شاخه یا نسخه معتبر نیست"):
        await service.archive_url("owner/repo", "bad;ref")

    archive = await service.download_archive("owner/repo", None, tmp_path / "archive", max_bytes=100)
    assert archive["filename"] == "owner-repo-dev.zip"
    assert archive["title"] == "owner/repo"
    assert archive["size"] == 11
    assert archive["path"].read_bytes() == b"PK\x03\x04zipdata"
    assert fetcher.download_calls[-1]["url"] == codeload

    asset = await service.download_asset("owner/repo", "v2.0", "app.zip", tmp_path / "asset", max_bytes=100)
    assert asset == {
        "path": tmp_path / "asset" / "app.zip",
        "size": 4,
        "filename": "app.zip",
        "title": "owner/repo v2.0",
    }
    assert asset["path"].read_bytes() == b"data"

    weird = await service.download_asset("owner/repo", "v2.0", "my app (1).zip", tmp_path / "weird", max_bytes=100)
    assert weird["filename"] == "my_app_1_.zip"
    assert weird["path"].name == "my_app_1_.zip"

    with pytest.raises(ServiceError, match="فایل موردنظر در نسخه‌های این مخزن پیدا نشد"):
        await service.download_asset("owner/repo", "v2.0", "missing.zip", tmp_path / "missing", max_bytes=100)
    with pytest.raises(ServiceError, match="فایل موردنظر در نسخه‌های این مخزن پیدا نشد"):
        await service.download_asset("owner/repo", "v9.9", "app.zip", tmp_path / "missing", max_bytes=100)
    with pytest.raises(ServiceError, match="حجم فایل انتخاب‌شده از سقف مجاز دانلود بیشتر است"):
        await service.download_asset("owner/repo", "v2.0", "huge.bin", tmp_path / "huge", max_bytes=10)

    fetcher.downloads[codeload] = b"x" * 200
    with pytest.raises(ServiceError, match="حجم آرشیو مخزن از سقف مجاز دانلود بیشتر است"):
        await service.download_archive("owner/repo", None, tmp_path / "archive2", max_bytes=100)

    fetcher.downloads[codeload] = FetchError("ارتباط قطع شد", retryable=True)
    with pytest.raises(ServiceError, match="ارتباط قطع شد") as exc:
        await service.download_archive("owner/repo", None, tmp_path / "archive3", max_bytes=100)
    assert exc.value.retryable is True


async def test_github_error_mapping(make_config) -> None:
    fetcher = FakeFetcher()
    fetcher.add("https://api.github.com/repos/owner/missing", *_json_route({"message": "Not Found"}, 404))
    fetcher.add(
        "https://api.github.com/repos/owner/limited",
        *_json_route({"message": "API rate limit exceeded"}, 403),
    )
    fetcher.add("https://api.github.com/repos/owner/forbidden", *_json_route({"message": "Forbidden"}, 403))
    fetcher.add("https://api.github.com/repos/owner/auth", *_json_route({"message": "Bad credentials"}, 401))
    fetcher.add("https://api.github.com/repos/owner/invalid", *_json_route({"message": "Validation Failed"}, 422))
    fetcher.add("https://api.github.com/repos/owner/broken", *_json_route({"message": "boom"}, 500))
    fetcher.add("https://api.github.com/repos/owner/garbage", "not-json")
    fetcher.add("https://api.github.com/repos/owner/net", FetchError("مهلت اتصال"))
    service = GithubService(make_config(), TTLCache(), fetcher)

    cases = [
        ("missing", "مخزن یا مورد درخواستی در گیت‌هاب پیدا نشد", False),
        ("limited", "سقف درخواست‌های گیت‌هاب پر شده است", True),
        ("forbidden", "سرویس گیت‌هاب خطای 403 برگرداند", False),
        ("auth", "دسترسی سرویس گیت‌هاب پیکربندی نشده یا معتبر نیست", False),
        ("invalid", "عبارت جستجوی گیت‌هاب معتبر نیست", False),
        ("broken", "سرویس گیت‌هاب خطای 500 برگرداند", True),
        ("garbage", "پاسخ گیت‌هاب قابل خواندن نبود", True),
        ("net", "ارتباط با گیت‌هاب برقرار نشد", True),
    ]
    for name, needle, retryable in cases:
        with pytest.raises(ServiceError, match=needle) as exc:
            await service.repo_info(f"owner/{name}")
        assert exc.value.retryable is retryable


async def test_github_admin_repo_file_crud_and_validation(make_config) -> None:
    from bale_bot.services.github import (
        ADMIN_FILE_MAX_BYTES,
        normalize_repo_path,
        validate_branch,
        validate_secret_name,
    )

    fetcher = FakeFetcher()
    repo_api = "https://api.github.com/repos/owner/repo"
    fetcher.add(
        repo_api,
        *_json_route(
            {
                "full_name": "owner/repo",
                "default_branch": "main",
                "private": True,
                "description": " Bot   repo ",
                "html_url": "https://github.com/owner/repo",
                "pushed_at": "2026-12-26T00:00:00Z",
                "permissions": {"push": True, "admin": False},
            }
        ),
    )
    fetcher.add(
        f"{repo_api}/contents",
        *_json_route(
            [
                {"name": "README.md", "type": "file", "path": "README.md", "size": 12, "sha": "f1"},
                {"name": "scripts", "type": "dir", "path": "scripts", "size": 0, "sha": "d1"},
            ]
        ),
    )
    file_content = "print('سلام')\n"
    encoded = base64.b64encode(file_content.encode("utf-8")).decode("ascii")
    fetcher.add(
        f"{repo_api}/contents/scripts/run.py",
        *_json_route(
            {
                "type": "file",
                "path": "scripts/run.py",
                "size": len(file_content.encode("utf-8")),
                "sha": "abc123",
                "encoding": "base64",
                "content": encoded,
                "html_url": "https://github.com/owner/repo/blob/main/scripts/run.py",
            }
        ),
    )
    fetcher.add(
        f"{repo_api}/contents/docs",
        *_json_route([{"name": "a.md", "type": "file", "path": "docs/a.md"}]),
    )
    fetcher.add(
        f"{repo_api}/contents/big.txt",
        *_json_route(
            {
                "type": "file",
                "path": "big.txt",
                "size": ADMIN_FILE_MAX_BYTES + 1,
                "sha": "b1",
                "encoding": "base64",
                "content": "",
            }
        ),
    )
    fetcher.add(
        f"{repo_api}/contents/bin.dat",
        *_json_route(
            {
                "type": "file",
                "path": "bin.dat",
                "size": 4,
                "sha": "b2",
                "encoding": "base64",
                "content": base64.b64encode(b"a\x00bc").decode("ascii"),
            }
        ),
    )
    fetcher.add(
        f"{repo_api}/contents/save.txt",
        *_json_route(
            {
                "content": {"path": "save.txt", "sha": "newsha", "html_url": "https://github.com/owner/repo/blob/main/save.txt"},
                "commit": {"sha": "commit123456", "html_url": "https://github.com/owner/repo/commit/commit123456"},
            },
            201,
        ),
    )
    fetcher.add(
        f"{repo_api}/contents/del.txt",
        *_json_route(
            {
                "content": None,
                "commit": {"sha": "commit999", "html_url": "https://github.com/owner/repo/commit/commit999"},
            }
        ),
    )
    service = GithubService(
        make_config(backup_repository="owner/repo", github_token="ghp_admin", backup_token="ghp_backup"),
        TTLCache(),
        fetcher,
    )
    assert service.admin_status() == {"repo": "owner/repo", "token": True, "secrets_token": True}
    info = await service.admin_repo_info()
    assert info["full_name"] == "owner/repo"
    assert info["default_branch"] == "main"
    assert info["private"] is True
    assert info["description"] == "Bot repo"
    assert info["can_push"] is True and info["can_admin"] is False
    assert fetcher.calls[0]["headers"]["Authorization"] == "Bearer ghp_admin"

    entries = await service.admin_list_dir("")
    assert [entry["name"] for entry in entries] == ["scripts", "README.md"]
    assert entries[0]["type"] == "dir"

    file = await service.admin_get_file("scripts/run.py")
    assert file["content"] == file_content
    assert file["sha"] == "abc123"
    assert file["size"] == len(file_content.encode("utf-8"))
    with pytest.raises(ServiceError) as exc:
        await service.admin_get_file("docs")
    assert exc.value.code == "is_dir"
    with pytest.raises(ServiceError) as exc:
        await service.admin_get_file("big.txt")
    assert exc.value.code == "too_large"
    with pytest.raises(ServiceError) as exc:
        await service.admin_get_file("bin.dat")
    assert exc.value.code == "binary"

    saved = await service.admin_save_file("save.txt", "new content\n", message="Update save.txt via test")
    assert saved["path"] == "save.txt"
    assert saved["commit"] == "commit123456"
    put_call = fetcher.calls[-1]
    assert put_call["method"] == "PUT"
    assert put_call["headers"]["Authorization"] == "Bearer ghp_admin"
    put_body = json.loads(put_call["data"].decode("utf-8"))
    assert put_body["message"] == "Update save.txt via test"
    assert base64.b64decode(put_body["content"]).decode("utf-8") == "new content\n"
    assert "sha" not in put_body

    updated = await service.admin_save_file("save.txt", "updated", sha="oldsha", branch="main")
    assert updated["sha"] == "newsha"
    update_body = json.loads(fetcher.calls[-1]["data"].decode("utf-8"))
    assert update_body["sha"] == "oldsha" and update_body["branch"] == "main"

    deleted = await service.admin_delete_file("del.txt", "delsha", message="Delete del.txt via test")
    assert deleted["commit"] == "commit999"
    delete_call = fetcher.calls[-1]
    assert delete_call["method"] == "DELETE"
    delete_body = json.loads(delete_call["data"].decode("utf-8"))
    assert delete_body["sha"] == "delsha" and delete_body["message"] == "Delete del.txt via test"

    with pytest.raises(ServiceError):
        await service.admin_save_file("save.txt", "x" * (ADMIN_FILE_MAX_BYTES + 1))

    anonymous = GithubService(make_config(backup_repository="owner/repo"), TTLCache(), FakeFetcher())
    assert anonymous.admin_status()["token"] is False
    with pytest.raises(ServiceError, match="BOT_GITHUB_TOKEN"):
        await anonymous.admin_list_dir("")
    backup_only = GithubService(
        make_config(backup_repository="owner/repo", backup_token="ghp_backup"), TTLCache(), FakeFetcher()
    )
    assert backup_only.admin_status() == {"repo": "owner/repo", "token": True, "secrets_token": False}
    with pytest.raises(ServiceError, match="BOT_GITHUB_TOKEN"):
        await backup_only.admin_list_secrets()

    assert normalize_repo_path(" /a/b.txt/ ") == "a/b.txt"
    assert normalize_repo_path("", allow_empty=True) == ""
    for bad in ("", "a//b", "../x", "a/./b", "a\\b"):
        with pytest.raises(ServiceError, match="مسیر فایل معتبر نیست"):
            normalize_repo_path(bad)
    assert validate_branch("feature/test-1") == "feature/test-1"
    for bad in ("", "/main", "main/", "a..b", "a//b", "a b"):
        with pytest.raises(ServiceError, match="نام شاخه معتبر نیست"):
            validate_branch(bad)
    assert validate_secret_name("BOT_GITHUB_TOKEN") == "BOT_GITHUB_TOKEN"
    for bad in ("", "1ABC", "BAD-NAME", "GITHUB_TOKEN"):
        with pytest.raises(ServiceError, match="نام سکرت"):
            validate_secret_name(bad)


async def test_github_admin_error_mapping(make_config) -> None:
    fetcher = FakeFetcher()
    base = "https://api.github.com/repos/owner/repo/actions"
    fetcher.add(f"{base}/workflows?per_page=100", *_json_route({"message": "Resource not accessible by integration"}, 403))
    fetcher.add(f"{base}/runs/11/cancel", *_json_route({"message": "Conflict"}, 409))
    fetcher.add(f"{base}/workflows/99/dispatches", "not-json")
    service = GithubService(make_config(backup_repository="owner/repo", github_token="ghp_admin"), TTLCache(), fetcher)
    with pytest.raises(ServiceError, match="دسترسی توکن مدیریت گیت‌هاب") as exc:
        await service.admin_list_workflows()
    assert exc.value.code == "unauthorized"
    with pytest.raises(ServiceError, match="تغییر کرده است") as exc:
        await service.admin_cancel_run(11)
    assert exc.value.code == "conflict"
    with pytest.raises(ServiceError, match="پاسخ گیت‌هاب قابل خواندن نبود"):
        await service.admin_workflow_dispatch(99, "main")
    with pytest.raises(ServiceError, match="نام سکرت"):
        await service.admin_delete_secret("GITHUB_TOKEN")


async def test_github_admin_workflows_and_secrets(make_config) -> None:
    from nacl import encoding, public

    fetcher = FakeFetcher()
    base = "https://api.github.com/repos/owner/repo/actions"
    fetcher.add(
        f"{base}/workflows?per_page=100",
        *_json_route(
            {
                "workflows": [
                    {"id": 5, "name": " Bale   Bot ", "path": ".github/workflows/run-bot.yml", "state": "active"},
                    {"id": 0, "name": "bad", "path": "x"},
                ]
            }
        ),
    )
    fetcher.add(
        f"{base}/workflows/5",
        *_json_route(
            {"id": 5, "name": "Bale Bot", "path": ".github/workflows/run-bot.yml", "state": "active"}
        ),
    )
    fetcher.add(
        f"{base}/workflows/5/runs?per_page=5",
        *_json_route(
            {
                "workflow_runs": [
                    {
                        "id": 100,
                        "run_number": 7,
                        "status": "in_progress",
                        "conclusion": None,
                        "head_branch": "main",
                        "event": "workflow_dispatch",
                        "display_title": "manual run",
                        "created_at": "2026-12-26T10:00:00Z",
                        "html_url": "https://github.com/owner/repo/actions/runs/100",
                        "actor": {"login": "Mehi-s"},
                    }
                ]
            }
        ),
    )
    fetcher.add(f"{base}/workflows/5/dispatches", "", 204)
    fetcher.add(f"{base}/workflows/5/disable", "", 204)
    fetcher.add(f"{base}/workflows/5/enable", "", 204)
    fetcher.add(f"{base}/runs/100/cancel", "", 202)

    private_key = public.PrivateKey.generate()
    public_key_b64 = private_key.public_key.encode(encoding.Base64Encoder()).decode("ascii")
    fetcher.add(
        f"{base}/secrets?per_page=100",
        *_json_route(
            {
                "total_count": 2,
                "secrets": [
                    {"name": "Z_SECRET", "updated_at": "2026-12-26T00:00:00Z"},
                    {"name": "A_SECRET", "updated_at": "2026-12-25T00:00:00Z"},
                ],
            }
        ),
    )
    fetcher.add(
        f"{base}/secrets/public-key",
        *_json_route({"key_id": "key123", "key": public_key_b64}),
    )
    fetcher.add(f"{base}/secrets/NEW_SECRET", "", 204)
    fetcher.add(f"{base}/secrets/OLD_SECRET", "", 204)
    service = GithubService(make_config(backup_repository="owner/repo", github_token="ghp_admin"), TTLCache(), fetcher)

    workflows = await service.admin_list_workflows()
    assert workflows == [
        {
            "id": 5,
            "name": "Bale Bot",
            "path": ".github/workflows/run-bot.yml",
            "state": "active",
            "html_url": "",
        }
    ]
    workflow = await service.admin_get_workflow(5)
    assert workflow["name"] == "Bale Bot" and workflow["state"] == "active"
    runs = await service.admin_workflow_runs(5, limit=5)
    assert runs[0]["id"] == 100 and runs[0]["status"] == "in_progress"
    assert runs[0]["branch"] == "main" and runs[0]["actor"] == "Mehi-s"

    dispatched = await service.admin_workflow_dispatch(
        5, "main", {"reason": "test", "flag": "true"}
    )
    assert dispatched == {"ref": "main"}
    dispatch_call = fetcher.calls[-1]
    assert dispatch_call["method"] == "POST"
    assert dispatch_call["url"] == f"{base}/workflows/5/dispatches"
    dispatch_body = json.loads(dispatch_call["data"].decode("utf-8"))
    assert dispatch_body == {"ref": "main", "inputs": {"reason": "test", "flag": "true"}}

    assert await service.admin_workflow_toggle(5, enable=False) == {"enabled": False}
    assert fetcher.calls[-1]["url"] == f"{base}/workflows/5/disable"
    assert await service.admin_workflow_toggle(5, enable=True) == {"enabled": True}
    assert fetcher.calls[-1]["url"] == f"{base}/workflows/5/enable"
    assert await service.admin_cancel_run(100) == {"run_id": 100}

    listing = await service.admin_list_secrets()
    assert listing["total_count"] == 2
    assert [item["name"] for item in listing["secrets"]] == ["A_SECRET", "Z_SECRET"]

    secret_value = "super-secret-value-123"
    saved = await service.admin_set_secret("NEW_SECRET", secret_value)
    assert saved == {"name": "NEW_SECRET"}
    secret_call = fetcher.calls[-1]
    assert secret_call["method"] == "PUT"
    assert secret_call["url"] == f"{base}/secrets/NEW_SECRET"
    secret_body = json.loads(secret_call["data"].decode("utf-8"))
    assert secret_body["key_id"] == "key123"
    assert secret_value not in str(secret_body)
    sealed = public.SealedBox(private_key)
    assert sealed.decrypt(base64.b64decode(secret_body["encrypted_value"])) == secret_value.encode("utf-8")
    assert await service.admin_delete_secret("OLD_SECRET") == {"name": "OLD_SECRET"}
    assert fetcher.calls[-1]["method"] == "DELETE"
    assert fetcher.calls[-1]["url"] == f"{base}/secrets/OLD_SECRET"


# --------------------------------------------------------------------------- web search


async def test_search_provider_and_google_parsing(make_config) -> None:
    plain = SearchService(make_config(), TTLCache(), FakeFetcher())
    assert plain.provider_name() == "خودکار"

    fetcher = FakeFetcher()
    fetcher.add(
        "https://www.googleapis.com/customsearch/v1?*",
        *_json_route(
            {
                "items": [
                    {"link": "https://a.example/page", "title": " A  Title ", "snippet": "Snip\n pet"},
                    {"link": "ftp://bad.example", "title": "bad"},
                    {"title": "no link"},
                ]
            }
        ),
    )
    service = SearchService(make_config(google_api_key="gkey", google_cse_id="gcx"), TTLCache(), fetcher)
    assert service.provider_name() == "Google"
    results = await service._google("hello world", 3)
    assert results == [
        {"title": "A Title", "url": "https://a.example/page", "snippet": "Snip pet", "source": "Google"}
    ]
    url = fetcher.calls[0]["url"]
    assert url.startswith("https://www.googleapis.com/customsearch/v1?")
    assert "key=gkey" in url
    assert "cx=gcx" in url
    assert "q=hello+world" in url
    assert "num=3" in url
    assert "safe=active" in url
    assert fetcher.calls[0]["max_bytes"] == 1_500_000

    empty_fetcher = FakeFetcher()
    empty_fetcher.add("https://www.googleapis.com/customsearch/v1?*", *_json_route({"items": []}))
    empty = SearchService(make_config(google_api_key="k", google_cse_id="c"), TTLCache(), empty_fetcher)
    with pytest.raises(ServiceError, match="جستجوی گوگل نتیجه‌ای پیدا نکرد"):
        await empty._google("hello", 3)


async def test_search_ddgs_parsing(make_config, monkeypatch) -> None:
    import ddgs

    recorded: list[tuple[Any, ...]] = []

    class FakeDDGS:
        def __init__(self, timeout: Any = None) -> None:
            self.timeout = timeout

        def text(
            self,
            query: str,
            max_results: int | None = None,
            safesearch: str | None = None,
            backend: str | None = None,
        ):
            recorded.append((backend, self.timeout, query, max_results, safesearch))
            return [
                {"title": " T1 ", "href": f"https://x.example/{backend}?utm_source=z", "body": " B\n1 "},
                {"title": "T2", "url": "https://y.example/", "snippet": "S2"},
                {"title": "bad", "href": "javascript:alert(1)"},
                "junk",
            ]

    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)
    service = SearchService(make_config(), TTLCache(), FakeFetcher())
    rows = await service._ddgs("query", 8)
    assert {item[0] for item in recorded} == set(DDGS_BACKENDS)
    assert len(recorded) == len(DDGS_BACKENDS)
    assert all(item[1:] == (12, "query", 8, "moderate") for item in recorded)
    assert rows[0] == {
        "title": "T1",
        "url": "https://x.example/brave?utm_source=z",
        "snippet": "B 1",
        "source": "Web",
    }
    assert rows[1] == {"title": "T2", "url": "https://y.example/", "snippet": "S2", "source": "Web"}
    assert len(rows) == 7


async def test_search_ddgs_dedupes_tracking_variants(make_config, monkeypatch) -> None:
    import ddgs

    class FakeDDGS:
        def __init__(self, timeout: Any = None) -> None:
            self.timeout = timeout

        def text(self, query: str, max_results: int | None = None, safesearch: str | None = None, backend: str | None = None):
            if backend == "brave":
                return [
                    {"title": "A", "href": "https://Example.com/page/?utm_source=x&fbclid=1"},
                    {"title": "B", "href": "https://b.example/1"},
                ]
            return [
                {"title": "A dup", "href": "https://example.com/page#frag"},
                {"title": f"Unique {backend}", "href": f"https://{backend}.example/result"},
            ]

    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)
    service = SearchService(make_config(), TTLCache(), FakeFetcher())
    rows = await service._ddgs("query", 10)
    assert len(rows) == 7
    assert rows[0]["url"] == "https://Example.com/page/?utm_source=x&fbclid=1"
    assert rows[1]["url"] == "https://b.example/1"
    assert sum(1 for row in rows if "example.com/page" in row["url"].lower()) == 1


async def test_search_bing_rss_parsing(make_config) -> None:
    rss = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
<item>
  <title>Bing  Title</title>
  <link>https://b.example/page</link>
  <description>&lt;b&gt;Hello&lt;/b&gt; &lt;span&gt;world&lt;/span&gt;</description>
</item>
<item>
  <title></title>
  <link>https://b2.example</link>
  <description>Second result</description>
</item>
<item>
  <title>Bad</title>
  <link>ftp://ignored</link>
  <description>Skipped</description>
</item>
</channel></rss>"""
    fetcher = FakeFetcher()
    fetcher.add("https://www.bing.com/search?format=rss*", rss, headers={"Content-Type": "application/rss+xml"})
    service = SearchService(make_config(), TTLCache(), fetcher)
    results = await service._bing_rss("hello world & more", 8)
    assert results == [
        {"title": "Bing Title", "url": "https://b.example/page", "snippet": "Hello world", "source": "Bing"},
        {"title": "https://b2.example", "url": "https://b2.example", "snippet": "Second result", "source": "Bing"},
    ]
    url = fetcher.calls[0]["url"]
    assert url.startswith("https://www.bing.com/search?format=rss&q=hello+world+%26+more")
    assert "count=8" in url

    limited = await service._bing_rss("hello world", 1)
    assert len(limited) == 1
    assert "count=1" in fetcher.calls[-1]["url"]


async def test_search_fallback_chain_and_cache(make_config, monkeypatch) -> None:
    fetcher = FakeFetcher()
    fetcher.add(
        "https://www.bing.com/search?format=rss*",
        "<rss><channel><item><title>Bing</title><link>https://bing.example</link><description>d</description></item></channel></rss>",
    )
    service = SearchService(make_config(google_api_key="k", google_cse_id="c"), TTLCache(), fetcher)
    calls: list[str] = []

    async def google_ok(query: str, limit: int):
        calls.append("google")
        return [{"title": "G", "url": "https://g.example", "snippet": "", "source": "Google"}]

    async def google_fail(query: str, limit: int):
        calls.append("google")
        raise ServiceError("google down", retryable=True)

    async def ddgs_ok(query: str, limit: int):
        calls.append("ddgs")
        return [{"title": "D", "url": "https://d.example", "snippet": "", "source": "Web"}]

    async def ddgs_fail(query: str, limit: int):
        calls.append("ddgs")
        raise RuntimeError("ddgs exploded")

    monkeypatch.setattr(service, "_google", google_ok)
    monkeypatch.setattr(service, "_ddgs", ddgs_ok)
    results = await service.search("hello world", limit=3)
    assert calls == ["google", "ddgs"]
    assert [item["source"] for item in results] == ["Google", "Web", "Bing"]
    await service.search("hello world", limit=3)
    assert calls == ["google", "ddgs"]
    assert len([call for call in fetcher.calls if "bing.com" in call["url"]]) == 1

    monkeypatch.setattr(service, "_google", google_fail)
    monkeypatch.setattr(service, "_ddgs", ddgs_ok)
    results = await service.search("second query", limit=3)
    assert calls == ["google", "ddgs", "google", "ddgs"]
    assert [item["source"] for item in results] == ["Web", "Bing"]

    monkeypatch.setattr(service, "_ddgs", ddgs_fail)
    results = await service.search("third query", limit=3)
    assert calls[-2:] == ["google", "ddgs"]
    assert results == [{"title": "Bing", "url": "https://bing.example", "snippet": "d", "source": "Bing"}]
    assert len([call for call in fetcher.calls if "bing.com" in call["url"]]) == 3

    async def bing_fail(query: str, limit: int):
        raise ServiceError("bing down", retryable=True)

    monkeypatch.setattr(service, "_bing_rss", bing_fail)
    with pytest.raises(ServiceError, match="جستجوی وب در حال حاضر نتیجه‌ای برنگرداند") as exc:
        await service.search("fourth query", limit=3)
    assert exc.value.retryable is True

    with pytest.raises(ServiceError, match="عبارت جستجو خیلی کوتاه است"):
        await service.search("  a  ")


# --------------------------------------------------------------------------- reader


async def test_reader_html_extraction_and_cache() -> None:
    html = """
    <html><head><title>  My  Page  </title><script>bad()</script><style>.x{}</style></head>
    <body>
      <header>Top</header><nav>Menu</nav>
      <article>
        <h1>Heading</h1>
        <p>First paragraph.</p>
        <ul><li>Item one</li><li>x</li></ul>
        <pre>code block</pre>
        <footer>Foot</footer>
      </article>
    </body></html>
    """
    fetcher = FakeFetcher()
    fetcher.add("https://example.com/article", html)
    fetcher.add("https://example.com/plainpage", "<html><head><title></title></head><body><p>Body text</p></body></html>")
    service = ReaderService(TTLCache(), fetcher)

    page = await service.read(" https://example.com/article ")
    assert page["url"] == "https://example.com/article"
    assert page["title"] == "My Page"
    assert "## Heading" in page["text"]
    assert "First paragraph." in page["text"]
    assert "• Item one" in page["text"]
    assert "code block" in page["text"]
    assert "bad()" not in page["text"]
    assert "Menu" not in page["text"]
    assert "Top" not in page["text"]
    assert "Foot" not in page["text"]
    assert "• x" not in page["text"]

    await service.read("https://example.com/article")
    assert len(fetcher.calls) == 1
    assert fetcher.calls[0]["max_bytes"] == 4_000_000
    assert "text/html" in fetcher.calls[0]["headers"]["Accept"]

    plain = await service.read("https://example.com/plainpage")
    assert plain["title"] == "example.com"
    assert plain["text"] == "Body text"


async def test_reader_plain_text_decode_and_fallbacks() -> None:
    fetcher = FakeFetcher()
    fetcher.add(
        "https://example.com/raw.txt",
        "Hello & <world>",
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )
    fetcher.add(
        "https://example.com/data.json",
        '{"a": 1}',
        headers={"Content-Type": "application/json"},
    )
    fetcher.add(
        "https://example.com/legacy",
        b'<html><head><meta charset="windows-1256"></head><body><p>\xe3\xd1\xcd\xc8\xc7</p></body></html>',
        headers={"Content-Type": "text/html"},
    )
    service = ReaderService(TTLCache(), fetcher)

    raw = await service.read("https://example.com/raw.txt")
    assert raw["title"] == "example.com"
    assert raw["text"] == "Hello & <world>"
    assert "&amp;" in raw["html"]
    assert "&lt;world>" in raw["html"]

    data = await service.read("https://example.com/data.json")
    assert data["text"] == '{"a": 1}'

    legacy = await service.read("https://example.com/legacy")
    assert legacy["text"] == "مرحبا"

    assert _decode("سلام".encode(), "text/html; charset=utf-8") == "سلام"
    assert _decode(b"hi", "text/html; charset=no-such-charset") == "hi"
    assert _decode(b'<meta charset="utf-8"><p>\xd8\xb3\xd9\x84\xd8\xa7\xd9\x85</p>', "text/html") == (
        '<meta charset="utf-8"><p>سلام</p>'
    )


async def test_reader_error_mapping() -> None:
    fetcher = FakeFetcher()
    fetcher.add("https://example.com/missing", "gone", status=404)
    fetcher.add("https://example.com/broken", "boom", status=500)
    fetcher.add("https://example.com/throttled", "slow", status=429)
    fetcher.add("https://example.com/huge", TooLargeError("too big"))
    fetcher.add("https://example.com/net", FetchError("ارتباط قطع شد", retryable=True))
    fetcher.add("https://example.com/file.pdf", "%PDF-1.4", headers={"Content-Type": "application/pdf"})
    fetcher.add("https://example.com/empty", "<html><body><script>x()</script></body></html>")
    service = ReaderService(TTLCache(), fetcher)

    with pytest.raises(ServiceError, match="با http یا https شروع شود"):
        await service.read("ftp://example.com/x")
    with pytest.raises(ServiceError, match="خطای 404") as exc:
        await service.read("https://example.com/missing")
    assert exc.value.retryable is False
    with pytest.raises(ServiceError, match="خطای 500") as exc:
        await service.read("https://example.com/broken")
    assert exc.value.retryable is True
    with pytest.raises(ServiceError, match="خطای 429") as exc:
        await service.read("https://example.com/throttled")
    assert exc.value.retryable is True
    with pytest.raises(ServiceError, match="حجم صفحه وب بیش از سقف مجاز است"):
        await service.read("https://example.com/huge")
    with pytest.raises(ServiceError, match="ارتباط قطع شد") as exc:
        await service.read("https://example.com/net")
    assert exc.value.retryable is True
    with pytest.raises(ServiceError, match="صفحه متنی نیست"):
        await service.read("https://example.com/file.pdf")
    with pytest.raises(ServiceError, match="متن قابل خواندنی در این صفحه پیدا نشد"):
        await service.read("https://example.com/empty")


def test_parse_github_input_accepts_plain_and_links() -> None:
    assert parse_github_input("owner/repo") == {"repo": "owner/repo", "view": "repo", "tag": None, "path": ""}
    assert parse_github_input("  owner/repo/  ") == {"repo": "owner/repo", "view": "repo", "tag": None, "path": ""}
    for value in (
        "https://github.com/owner/repo",
        "http://www.github.com/owner/repo/",
        "https://github.com/owner/repo.git",
        "github.com/owner/repo",
        "www.github.com/owner/repo?tab=readme#top",
        "git@github.com:owner/repo.git",
    ):
        assert parse_github_input(value) == {"repo": "owner/repo", "view": "repo", "tag": None, "path": ""}
    assert parse_github_input("https://github.com/owner/repo/releases")["view"] == "releases"
    assert parse_github_input("https://github.com/owner/repo/releases/tag/v1.2.3") == {
        "repo": "owner/repo",
        "view": "release",
        "tag": "v1.2.3",
        "path": "",
    }
    assert parse_github_input("https://github.com/owner/repo/releases/tag/v1%2Bbuild")["tag"] == "v1+build"
    assert parse_github_input("https://github.com/owner/repo/tree/main/src/app") == {
        "repo": "owner/repo",
        "view": "browse",
        "tag": None,
        "path": "src/app",
    }
    assert parse_github_input("https://github.com/owner/repo/blob/main/My%20File.md") == {
        "repo": "owner/repo",
        "view": "browse",
        "tag": None,
        "path": "My File.md",
    }
    assert parse_github_input("https://github.com/owner/repo/tree/main")["path"] == ""
    assert parse_github_input("https://github.com/owner/repo/issues")["view"] == "repo"
    for bad in (
        "",
        "nope",
        "owner/..",
        "owner/repo?x=1",
        "https://github.com/owner",
        "https://gitlab.com/owner/repo",
        "git@github.com:owner",
    ):
        with pytest.raises(ServiceError, match="نام مخزن باید به شکل owner/repo باشد"):
            parse_github_input(bad)
    with pytest.raises(ServiceError, match="مسیر داخل مخزن معتبر نیست"):
        parse_github_input("https://github.com/owner/repo/tree/main/../etc")
    with pytest.raises(ServiceError, match="برچسب نسخه"):
        parse_github_input("https://github.com/owner/repo/releases/tag/..")


async def test_github_repo_info_accepts_url(make_config) -> None:
    fetcher = FakeFetcher()
    fetcher.add(
        "https://api.github.com/repos/owner/repo",
        *_json_route({"full_name": "owner/repo", "default_branch": "main"}),
    )
    service = GithubService(make_config(), TTLCache(), fetcher)
    info = await service.repo_info("https://github.com/owner/repo/releases")
    assert info["full_name"] == "owner/repo"
    assert info["url"] == "https://github.com/owner/repo"
