from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import time
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit, urlunsplit

from ..cache import TTLCache
from ..config import Config
from ..http import FetchError, SafeFetcher, TooLargeError
from .errors import ServiceError

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_CLIENT_ATTEMPTS: tuple[str | None, ...] = (
    None,
    "android_vr",
    "android",
    "tv",
    "tv_samsung",
    "tv_downgraded",
    "web_embedded",
    "ios",
    "visionos",
    "ios_producer",
    "mweb",
    "web_safari",
)
_CLIENT_FAILURE_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "bot check",
    "confirm you're not a bot",
    "po_token",
    "po token",
    "player response",
    "failed to extract",
    "unable to extract",
    "requested format is not available",
    "not available on this app",
    "client",
)
INVIDIOUS_LIST_URL = "https://api.invidious.io/instances.json?pretty=1&sort_by=type,users"
INVIDIOUS_FALLBACK_HOSTS = (
    "https://yt.chocolatemoo53.com",
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://invidious.tiekoetter.com",
    "https://yewtu.be",
    "https://iv.melmac.space",
    "https://invidious.privacyredirect.com",
)
INVIDIOUS_AUDIO_LABEL = "صوت (M4A)"
PIPED_FALLBACK_APIS = (
    "https://api.piped.private.coffee",
    "https://pipedapi.reallyaweso.me",
)
_INVIDIOUS_INSTANCE_TTL = 900.0
_INVIDIOUS_LIST_TTL = 3600.0
_JSON_DECODER = json.JSONDecoder()
_DIGIT_TRANSLATION = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _clean(text: Any, limit: int = 120) -> str:
    value = " ".join(str(text or "").split())
    return value[:limit]


def _text_value(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    simple = node.get("simpleText")
    if isinstance(simple, str) and simple.strip():
        return simple
    runs = node.get("runs")
    if isinstance(runs, list):
        return "".join(str(run.get("text") or "") for run in runs if isinstance(run, dict))
    content = node.get("content")
    return content if isinstance(content, str) else ""


def _extract_json_object(html: str, name: str) -> dict[str, Any] | None:
    start = 0
    while True:
        index = html.find(name, start)
        if index < 0:
            return None
        cursor = index + len(name)
        start = cursor
        equals = html.find("=", cursor)
        if equals < 0 or equals - cursor > 16:
            continue
        brace = equals + 1
        while brace < len(html) and html[brace] in " \t\r\n":
            brace += 1
        if brace >= len(html) or html[brace] != "{":
            continue
        try:
            data, _ = _JSON_DECODER.raw_decode(html, brace)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data


def _parse_clock(value: Any) -> int | None:
    text = str(value or "").translate(_DIGIT_TRANSLATION).strip()
    if not text:
        return None
    parts = text.split(":")
    if not all(part.strip().isdigit() for part in parts):
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total


def _parse_views(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    text = str(value or "").translate(_DIGIT_TRANSLATION).replace(",", "").replace("٬", "").strip()
    if not text:
        return None
    if "no view" in text.lower():
        return 0
    match = re.search(r"(\d+(?:\.\d+)?)\s*([KMB]?)", text, re.IGNORECASE)
    if not match:
        return None
    number = float(match.group(1))
    scale = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[match.group(2).upper()]
    return int(number * scale)


def _video_item(
    video_id: str,
    *,
    title: Any,
    channel: Any,
    duration: Any,
    views: Any,
    thumbnail: Any = "",
) -> dict[str, Any]:
    duration_value = duration if isinstance(duration, (int, float)) else _parse_clock(duration)
    return {
        "id": video_id,
        "title": _clean(title or "بدون عنوان", 100),
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "channel": _clean(channel or "", 60),
        "duration": duration_value,
        "views": _parse_views(views),
        "thumbnail": str(thumbnail or "") or f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
    }


def parse_video_id(value: str) -> str | None:
    text = (value or "").strip()
    if VIDEO_ID_RE.match(text):
        return text
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if host == "youtu.be":
        candidate = parts.path.strip("/").split("/")[0]
        return candidate if VIDEO_ID_RE.match(candidate) else None
    if host not in YOUTUBE_HOSTS:
        return None
    if parts.path == "/watch":
        for pair in parts.query.split("&"):
            if pair.startswith("v="):
                candidate = pair[2:]
                return candidate if VIDEO_ID_RE.match(candidate) else None
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) >= 2 and segments[0] in {"shorts", "embed", "live", "v"}:
        candidate = segments[1]
        return candidate if VIDEO_ID_RE.match(candidate) else None
    return None


def normalize_channel_input(value: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ServiceError("نام یا نشانی کانال را وارد کنید.")
    if text.startswith("http://") or text.startswith("https://"):
        parts = urlsplit(text)
        if (parts.hostname or "").lower() not in YOUTUBE_HOSTS:
            raise ServiceError("فقط نشانی‌های یوتیوب پذیرفته می‌شوند.")
        path = parts.path.rstrip("/")
        if "/videos" not in path and "/shorts" not in path and "/streams" not in path:
            path = f"{path}/videos"
        return urlunsplit(("https", "www.youtube.com", path, "", ""))
    if text.startswith("youtube.com/") or text.startswith("www.youtube.com/"):
        return normalize_channel_input("https://" + text)
    if text.startswith("@"):
        handle = text[1:]
    elif text.startswith("UC") and len(text) >= 20 and "/" not in text and " " not in text:
        return f"https://www.youtube.com/channel/{text}/videos"
    else:
        handle = text.replace(" ", "")
    if not re.fullmatch(r"[\w.\-]{2,100}", handle, re.UNICODE):
        raise ServiceError("نام کانال معتبر نیست. نمونه: @channel یا نشانی کامل کانال.")
    return f"https://www.youtube.com/@{quote_plus(handle)}/videos"


def _estimate_size(fmt: dict[str, Any], duration: float) -> int | None:
    for key in ("filesize", "filesize_approx"):
        value = fmt.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if tbr and duration > 0:
        return int(float(tbr) * 1000 / 8 * duration)
    return None


def _invidious_mime(fmt: dict[str, Any]) -> str:
    return str(fmt.get("type") or "").split(";")[0].strip().lower()


def _invidious_height(fmt: dict[str, Any]) -> int:
    for key in ("qualityLabel", "resolution"):
        match = re.match(r"(\d+)p", str(fmt.get(key) or ""))
        if match:
            return int(match.group(1))
    match = re.search(r"x(\d+)$", str(fmt.get("size") or ""))
    if match:
        return int(match.group(1))
    return 0


def _invidious_size(fmt: dict[str, Any], duration: float) -> int | None:
    clen = fmt.get("clen")
    if clen is not None:
        try:
            value = int(str(clen))
        except ValueError:
            value = 0
        if value > 0:
            return value
    bitrate = fmt.get("bitrate")
    if bitrate and duration > 0:
        try:
            return int(float(str(bitrate)) / 8 * duration)
        except ValueError:
            return None
    return None


def _invidious_is_m4a_audio(fmt: dict[str, Any]) -> bool:
    mime = _invidious_mime(fmt)
    if mime == "audio/mp4":
        return True
    return str(fmt.get("container") or "").lower() in {"m4a", "mp4"} and mime.startswith("audio/")


def _invidious_bitrate(fmt: dict[str, Any]) -> int:
    try:
        return int(float(str(fmt.get("bitrate") or 0)))
    except ValueError:
        return 0


class YoutubeService:
    def __init__(self, config: Config, cache: TTLCache, fetcher: SafeFetcher | None = None) -> None:
        self.config = config
        self.cache = cache
        self.fetcher = fetcher
        self._cookies_file: Path | None = None
        self._invidious_host: str | None = None
        self._invidious_host_at = 0.0
        self._invidious_list: list[str] = []
        self._invidious_list_at = 0.0

    def _common_args(self) -> list[str]:
        args = ["--ignore-config", "--no-warnings", "--socket-timeout", "20", "--retries", "2"]
        if self.config.youtube_proxy:
            args += ["--proxy", self.config.youtube_proxy]
        cookies = self.config.youtube_cookies
        if cookies:
            candidate = Path(cookies)
            if candidate.exists():
                args += ["--cookies", str(candidate)]
            elif "\n" in cookies or "\t" in cookies or cookies.startswith("# Netscape"):
                self.config.temp_root.mkdir(parents=True, exist_ok=True)
                cookie_path = self.config.temp_root / "youtube.cookies.txt"
                if not cookie_path.exists() or cookie_path.read_text(encoding="utf-8", errors="ignore") != cookies:
                    cookie_path.write_text(cookies, encoding="utf-8")
                self._cookies_file = cookie_path
                args += ["--cookies", str(cookie_path)]
        return args

    async def _run(self, args: list[str], timeout: float = 60) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "yt_dlp",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError as exc:
            process.kill()
            await process.wait()
            raise ServiceError("پردازش ویدیو بیش از حد طول کشید. دوباره تلاش کنید.", retryable=True) from exc
        return (
            process.returncode if process.returncode is not None else 1,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    def _friendly_error(self, stderr: str) -> ServiceError:
        low = stderr.lower()
        if "age" in low and ("restricted" in low or "confirm your age" in low):
            return ServiceError("این ویدیو به دلیل محدودیت سنی قابل دریافت نیست.")
        if "sign in to confirm" in low or "not a bot" in low or ("bot" in low and "check" in low):
            return ServiceError(
                "یوتیوب موقتاً درخواست را به دلیل بررسی ربات رد کرد. کمی بعد دوباره تلاش کنید.",
                retryable=True,
                code="bot_check",
            )
        if "requested format is not available" in low or "format is not available" in low:
            return ServiceError(
                "دریافت اطلاعات از یوتیوب ناموفق بود. کمی بعد دوباره تلاش کنید.",
                retryable=True,
                code="client_format",
            )
        if "private video" in low:
            return ServiceError("این ویدیو خصوصی است و قابل دریافت نیست.")
        if "video unavailable" in low or "not available" in low or "removed" in low:
            return ServiceError("این ویدیو در دسترس نیست یا حذف شده است.")
        if "unsupported url" in low:
            return ServiceError("نشانی ویدیو معتبر نیست.")
        if "copyright" in low:
            return ServiceError("این محتوا به دلیل محدودیت حق نشر قابل دریافت نیست.")
        if "ffmpeg" in low or "ffprobe" in low:
            return ServiceError("ابزار تبدیل ویدیو روی سرور در دسترس نیست.", retryable=False, code="ffmpeg")
        return ServiceError("دریافت اطلاعات از یوتیوب ناموفق بود. کمی بعد دوباره تلاش کنید.", retryable=True)

    @staticmethod
    def _client_error_retryable(stderr: str, error: ServiceError) -> bool:
        if error.code in {"bot_check", "client_format"}:
            return True
        if error.message.startswith("این ویدیو") or "حق نشر" in error.message or error.code == "ffmpeg":
            return False
        low = stderr.lower()
        return any(marker in low for marker in _CLIENT_FAILURE_MARKERS)

    async def _run_with_clients(self, args: list[str], *, timeout: float = 60) -> tuple[int, str, str]:
        """Run yt-dlp with alternate player clients until one is not bot-checked."""
        deadline = time.monotonic() + timeout
        last_code, last_stdout, last_stderr = 1, "", ""
        last_error: ServiceError | None = None
        for client in YOUTUBE_CLIENT_ATTEMPTS:
            remaining = deadline - time.monotonic()
            if remaining <= 3:
                break
            client_args = ["--extractor-args", f"youtube:player_client={client}"] if client else []
            attempt = self._common_args() + client_args + args
            try:
                code, stdout, stderr = await self._run(attempt, timeout=remaining)
            except ServiceError as exc:
                last_error = exc
                continue
            if code == 0:
                return code, stdout, stderr
            last_code, last_stdout, last_stderr = code, stdout, stderr
            error = self._friendly_error(stderr)
            last_error = error
            if not self._client_error_retryable(stderr, error):
                raise error
        if last_error is not None:
            raise last_error
        return last_code, last_stdout, last_stderr

    # --- Alternative frontend fallback -----------------------------------
    async def _get_json(
        self, url: str, *, max_bytes: int = 2_000_000, headers: dict[str, str] | None = None
    ) -> Any:
        if self.fetcher is not None:
            return await self.fetcher.fetch_json(url, max_bytes=max_bytes, headers=headers)
        async with SafeFetcher(timeout=15) as fetcher:
            return await fetcher.fetch_json(url, max_bytes=max_bytes, headers=headers)

    async def _fetch_html(self, url: str, *, max_bytes: int = 4_000_000) -> str | None:
        fetcher = self.fetcher
        own = fetcher is None
        if own:
            fetcher = SafeFetcher(timeout=20)
            await fetcher.__aenter__()
        try:
            assert fetcher is not None
            _, status, _, body = await asyncio.wait_for(
                fetcher.fetch_bytes(
                    url, max_bytes=max_bytes, headers={"Accept-Language": "en-US,en;q=0.8"}
                ),
                timeout=20,
            )
        except (FetchError, TimeoutError, OSError):
            return None
        finally:
            if own and fetcher is not None:
                await fetcher.close()
        if status != 200:
            return None
        return body.decode("utf-8", errors="replace")

    async def _https_json(self, url: str, *, max_bytes: int = 3_000_000) -> Any:
        return await asyncio.wait_for(
            self._get_json(url, max_bytes=max_bytes, headers={"Accept-Language": "en-US,en;q=0.8"}),
            timeout=10,
        )

    async def _html_search_videos(self, text: str, limit: int) -> list[dict[str, Any]] | None:
        html = await self._fetch_html(
            "https://www.youtube.com/results?search_query=" + quote_plus(text), max_bytes=4_000_000
        )
        if not html:
            return None
        data = _extract_json_object(html, "ytInitialData")
        if data is None:
            return None
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        def walk(node: Any) -> None:
            if len(results) >= limit:
                return
            if isinstance(node, dict):
                renderer = node.get("videoRenderer")
                if isinstance(renderer, dict):
                    video_id = str(renderer.get("videoId") or "")
                    if VIDEO_ID_RE.match(video_id) and video_id not in seen:
                        seen.add(video_id)
                        results.append(
                            _video_item(
                                video_id,
                                title=_text_value(renderer.get("title")),
                                channel=_text_value(
                                    renderer.get("ownerText")
                                    or renderer.get("longBylineText")
                                    or renderer.get("shortBylineText")
                                ),
                                duration=_text_value(renderer.get("lengthText")),
                                views=_text_value(renderer.get("viewCountText")),
                            )
                        )
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(data)
        return results

    async def _piped_search(self, text: str, limit: int) -> list[dict[str, Any]] | None:
        for api in PIPED_FALLBACK_APIS:
            try:
                data = await self._https_json(f"{api}/search?q={quote_plus(text)}&filter=videos")
            except (FetchError, TimeoutError, OSError, ValueError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                continue
            results: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in data["items"]:
                if not isinstance(item, dict):
                    continue
                if item.get("type") not in (None, "stream"):
                    continue
                raw_url = str(item.get("url") or "")
                if raw_url.startswith("/"):
                    raw_url = "https://www.youtube.com" + raw_url
                video_id = parse_video_id(raw_url)
                if not video_id or video_id in seen:
                    continue
                seen.add(video_id)
                results.append(
                    _video_item(
                        video_id,
                        title=item.get("title"),
                        channel=item.get("uploaderName"),
                        duration=item.get("duration"),
                        views=item.get("views"),
                        thumbnail=item.get("thumbnail"),
                    )
                )
                if len(results) >= limit:
                    break
            return results
        return None

    async def _invidious_search(self, text: str, limit: int) -> list[dict[str, Any]] | None:
        hosts = await self._invidious_candidates()
        attempted: set[str] = set()
        for host in hosts:
            attempted.add(host)
            results = await self._invidious_search_host(host, text, limit)
            if results is not None:
                return results
        try:
            dynamic = await self._invidious_dynamic_hosts()
        except (FetchError, TimeoutError, OSError, ValueError):
            dynamic = []
        for host in dynamic:
            if host in attempted:
                continue
            results = await self._invidious_search_host(host, text, limit)
            if results is not None:
                return results
        return None

    async def _invidious_search_host(
        self, host: str, text: str, limit: int
    ) -> list[dict[str, Any]] | None:
        url = f"{host}/api/v1/search?q={quote_plus(text)}&type=video&sort_by=relevance"
        try:
            data = await self._https_json(url, max_bytes=2_000_000)
        except (FetchError, TimeoutError, OSError, ValueError):
            return None
        if not isinstance(data, list):
            return None
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in data:
            if not isinstance(item, dict):
                continue
            video_id = str(item.get("videoId") or "")
            if not VIDEO_ID_RE.match(video_id) or video_id in seen:
                continue
            seen.add(video_id)
            results.append(
                _video_item(
                    video_id,
                    title=item.get("title"),
                    channel=item.get("author"),
                    duration=item.get("lengthSeconds"),
                    views=item.get("viewCount"),
                )
            )
            if len(results) >= limit:
                break
        self._invidious_host = host
        self._invidious_host_at = time.monotonic()
        return results

    async def _search_videos_fallback(self, text: str, limit: int) -> list[dict[str, Any]] | None:
        html_results = await self._html_search_videos(text, limit)
        if html_results is not None:
            return html_results
        piped_results = await self._piped_search(text, limit)
        if piped_results is not None:
            return piped_results
        return await self._invidious_search(text, limit)

    async def _html_channel_recent(self, url: str, limit: int) -> dict[str, Any] | None:
        html = await self._fetch_html(url, max_bytes=4_000_000)
        if not html:
            return None
        data = _extract_json_object(html, "ytInitialData")
        if data is None:
            return None
        name = ""
        metadata = data.get("metadata")
        if isinstance(metadata, dict):
            renderer = metadata.get("channelMetadataRenderer")
            if isinstance(renderer, dict):
                name = _clean(renderer.get("title") or "", 80)
        if not name:
            match = re.search(
                r"""<meta[^>]+property=["']og:title["'][^>]+content=["']([^"']+)""",
                html,
                re.IGNORECASE,
            ) or re.search(
                r"""<meta[^>]+content=["']([^"']+)["'][^>]+property=["']og:title["']""",
                html,
                re.IGNORECASE,
            )
            if match:
                name = _clean(unescape(match.group(1)), 80)
        videos: list[dict[str, Any]] = []
        seen: set[str] = set()

        def walk(node: Any) -> None:
            if len(videos) >= limit:
                return
            if isinstance(node, dict):
                lockup = node.get("lockupViewModel")
                if isinstance(lockup, dict):
                    content_id = str(lockup.get("contentId") or "")
                    content_type = str(lockup.get("contentType") or "")
                    if VIDEO_ID_RE.match(content_id) and "VIDEO" in content_type.upper() and content_id not in seen:
                        metadata_model = lockup.get("metadata")
                        metadata_model = (
                            metadata_model.get("lockupMetadataViewModel")
                            if isinstance(metadata_model, dict)
                            else None
                        )
                        title = ""
                        views_text = ""
                        if isinstance(metadata_model, dict):
                            title = _text_value(metadata_model.get("title"))
                            metadata_content = metadata_model.get("metadata")
                            content_model = (
                                metadata_content.get("contentMetadataViewModel")
                                if isinstance(metadata_content, dict)
                                else None
                            )
                            rows = (
                                content_model.get("metadataRows")
                                if isinstance(content_model, dict)
                                else None
                            )
                            for row in rows or []:
                                if not isinstance(row, dict):
                                    continue
                                for part in row.get("metadataParts") or []:
                                    if not isinstance(part, dict):
                                        continue
                                    label = str(part.get("accessibilityLabel") or "")
                                    text = _text_value(part.get("text"))
                                    if not text:
                                        continue
                                    if "view" in label.lower() or "بازدید" in label:
                                        views_text = text
                                        break
                                    if not views_text and _parse_views(text) is not None:
                                        views_text = text
                        duration_text = ""
                        thumbnail = ""
                        image_model = lockup.get("contentImage")
                        thumbnail_model = (
                            image_model.get("thumbnailViewModel")
                            if isinstance(image_model, dict)
                            else None
                        )
                        if isinstance(thumbnail_model, dict):
                            image = thumbnail_model.get("image")
                            if isinstance(image, dict):
                                sources = image.get("sources")
                                if isinstance(sources, list):
                                    for source in sources:
                                        if isinstance(source, dict) and source.get("url"):
                                            thumbnail = str(source["url"])
                            for overlay in thumbnail_model.get("overlays") or []:
                                if not isinstance(overlay, dict):
                                    continue
                                bottom = overlay.get("thumbnailBottomOverlayViewModel")
                                if not isinstance(bottom, dict):
                                    continue
                                for badge in bottom.get("badges") or []:
                                    if not isinstance(badge, dict):
                                        continue
                                    badge_model = badge.get("thumbnailBadgeViewModel")
                                    if isinstance(badge_model, dict):
                                        candidate = str(badge_model.get("text") or "")
                                        if _parse_clock(candidate) is not None:
                                            duration_text = candidate
                                            break
                                if duration_text:
                                    break
                        seen.add(content_id)
                        videos.append(
                            _video_item(
                                content_id,
                                title=title,
                                channel=name,
                                duration=duration_text,
                                views=views_text,
                                thumbnail=thumbnail,
                            )
                        )
                    return
                renderer = node.get("videoRenderer") or node.get("gridVideoRenderer")
                if isinstance(renderer, dict):
                    video_id = str(renderer.get("videoId") or "")
                    if VIDEO_ID_RE.match(video_id) and video_id not in seen:
                        seen.add(video_id)
                        duration_text = _text_value(renderer.get("lengthText"))
                        if not duration_text:
                            for overlay in renderer.get("thumbnailOverlays") or []:
                                if not isinstance(overlay, dict):
                                    continue
                                status = overlay.get("thumbnailOverlayTimeStatusRenderer")
                                if isinstance(status, dict):
                                    duration_text = _text_value(status.get("text"))
                                    if duration_text:
                                        break
                        videos.append(
                            _video_item(
                                video_id,
                                title=_text_value(renderer.get("title")),
                                channel=name,
                                duration=duration_text,
                                views=_text_value(renderer.get("viewCountText")),
                            )
                        )
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(data)
        return {"channel": name or "کانال", "url": url, "videos": videos}

    async def _piped_video(self, video_id: str) -> dict[str, Any] | None:
        for api in PIPED_FALLBACK_APIS:
            try:
                data = await self._https_json(f"{api}/streams/{video_id}", max_bytes=3_000_000)
            except (FetchError, TimeoutError, OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("videoStreams") or data.get("audioStreams"):
                return data
        return None

    @staticmethod
    def _piped_to_invidious(video_id: str, data: dict[str, Any]) -> dict[str, Any]:
        adaptive: list[dict[str, Any]] = []
        progressive: list[dict[str, Any]] = []

        def format_entry(stream: dict[str, Any], fallback_kind: str) -> dict[str, Any]:
            mime = str(stream.get("mimeType") or "").split(";")[0].strip().lower()
            fmt = str(stream.get("format") or "").upper()
            if not mime:
                if fmt in {"MP4", "MPEG_4"}:
                    mime = "video/mp4" if fallback_kind == "video" else "audio/mp4"
                elif fmt == "WEBM":
                    mime = "video/webm" if fallback_kind == "video" else "audio/webm"
                elif fmt == "M4A":
                    mime = "audio/mp4"
                else:
                    mime = "video/mp4" if fallback_kind == "video" else "audio/mp4"
            quality = str(stream.get("quality") or "").strip()
            height = 0
            try:
                height = int(stream.get("height") or 0)
            except (TypeError, ValueError):
                height = 0
            label = quality if re.fullmatch(r"\d+p", quality) else ""
            if not label and height > 0:
                label = f"{height}p"
            clen = 0
            try:
                clen = int(stream.get("contentLength") or 0)
            except (TypeError, ValueError):
                clen = 0
            entry: dict[str, Any] = {
                "type": mime,
                "url": str(stream.get("url") or ""),
                "bitrate": stream.get("bitrate") or 0,
                "qualityLabel": label,
                "container": fmt.lower(),
            }
            if clen > 0:
                entry["clen"] = clen
            if height > 0:
                entry["height"] = height
            return entry

        for stream in data.get("videoStreams") or []:
            if not isinstance(stream, dict) or not stream.get("url"):
                continue
            entry = format_entry(stream, "video")
            if not _invidious_mime(entry).startswith("video/") or not _invidious_height(entry):
                continue
            if stream.get("videoOnly"):
                adaptive.append(entry)
            else:
                progressive.append(entry)
        for stream in data.get("audioStreams") or []:
            if not isinstance(stream, dict) or not stream.get("url"):
                continue
            entry = format_entry(stream, "audio")
            if _invidious_mime(entry).startswith("audio/"):
                adaptive.append(entry)
        return {
            "videoId": video_id,
            "title": _clean(data.get("title") or "ویدیو", 100),
            "author": _clean(data.get("uploader") or "", 60),
            "lengthSeconds": data.get("duration") or 0,
            "adaptiveFormats": adaptive,
            "formatStreams": progressive,
            "liveNow": bool(data.get("livestream")),
            "isUpcoming": False,
        }

    async def _fetch_stream(self, url: str, dest: Path, *, max_bytes: int, timeout: float = 600) -> None:
        if self.fetcher is not None:
            await self.fetcher.download_to(url, dest, max_bytes=max_bytes, timeout=timeout)
            return
        async with SafeFetcher(timeout=timeout) as fetcher:
            await fetcher.download_to(url, dest, max_bytes=max_bytes, timeout=timeout)

    async def _run_ffmpeg(self, args: list[str], timeout: float = 240) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise ServiceError("ابزار تبدیل ویدیو روی سرور در دسترس نیست.", code="ffmpeg") from exc
        try:
            _, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError as exc:
            process.kill()
            await process.wait()
            raise ServiceError("پردازش ویدیو بیش از حد طول کشید. دوباره تلاش کنید.", retryable=True) from exc
        if process.returncode != 0:
            raise ServiceError("پردازش ویدیو ناموفق بود. دوباره تلاش کنید.", retryable=True)

    async def _invidious_dynamic_hosts(self) -> list[str]:
        now = time.monotonic()
        if now - self._invidious_list_at < _INVIDIOUS_LIST_TTL:
            return list(self._invidious_list)
        self._invidious_list_at = now
        hosts: list[str] = []
        try:
            data = await asyncio.wait_for(
                self._get_json(INVIDIOUS_LIST_URL, max_bytes=1_000_000), timeout=12
            )
        except Exception:  # noqa: BLE001 - directory is optional
            data = None
        if isinstance(data, list):
            for entry in data:
                if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                    continue
                info = entry[1]
                if not isinstance(info, dict) or info.get("type") != "https" or info.get("api") is False:
                    continue
                uri = str(info.get("uri") or "").strip().rstrip("/")
                if uri.startswith("https://") and uri not in hosts:
                    hosts.append(uri)
                if len(hosts) >= 12:
                    break
        self._invidious_list = hosts
        return list(hosts)

    async def _invidious_candidates(self) -> list[str]:
        hosts: list[str] = []
        if self._invidious_host and time.monotonic() - self._invidious_host_at < _INVIDIOUS_INSTANCE_TTL:
            hosts.append(self._invidious_host)
        for host in INVIDIOUS_FALLBACK_HOSTS:
            if host not in hosts:
                hosts.append(host)
        return hosts

    async def _invidious_fetch(self, host: str, video_id: str) -> dict[str, Any] | None:
        url = f"{host}/api/v1/videos/{video_id}?local=true"
        try:
            data = await asyncio.wait_for(
                self._get_json(url, max_bytes=2_000_000, headers={"Accept-Language": "en-US,en;q=0.8"}),
                timeout=8,
            )
        except Exception:  # noqa: BLE001 - try the next public instance
            return None
        if (
            isinstance(data, dict)
            and data.get("videoId") == video_id
            and (data.get("adaptiveFormats") or data.get("formatStreams"))
        ):
            self._invidious_host = host
            self._invidious_host_at = time.monotonic()
            return data
        return None

    async def _invidious_video(
        self, video_id: str, exclude: set[str] | None = None
    ) -> tuple[str, dict[str, Any]]:
        hosts = await self._invidious_candidates()
        for host in hosts:
            if exclude and host in exclude:
                continue
            data = await self._invidious_fetch(host, video_id)
            if data is not None:
                return host, data
        for host in await self._invidious_dynamic_hosts():
            if host in hosts or (exclude and host in exclude):
                continue
            data = await self._invidious_fetch(host, video_id)
            if data is not None:
                return host, data
        raise ServiceError(
            "سرویس جایگزین یوتیوب در دسترس نیست. کمی بعد دوباره تلاش کنید.",
            retryable=True,
            code="invidious_unavailable",
        )

    @staticmethod
    def _invidious_info(
        video_id: str,
        data: dict[str, Any],
        *,
        allowed_qualities: list[int],
        max_duration: int,
    ) -> dict[str, Any]:
        if data.get("liveNow") or data.get("isUpcoming"):
            raise ServiceError("ویدیوهای زنده و پخش‌های زمان‌بندی‌شده پشتیبانی نمی‌شوند.")
        try:
            duration = int(float(data.get("lengthSeconds") or 0))
        except (TypeError, ValueError):
            duration = 0
        if duration <= 0:
            raise ServiceError("مدت این ویدیو نامشخص است و امکان دانلود آن نیست.")
        if max_duration and duration > max_duration:
            raise ServiceError("مدت این ویدیو از سقف مجاز بیشتر است.")
        adaptive = [
            fmt
            for fmt in data.get("adaptiveFormats") or []
            if isinstance(fmt, dict) and fmt.get("url")
        ]
        progressive = [
            fmt for fmt in data.get("formatStreams") or [] if isinstance(fmt, dict) and fmt.get("url")
        ]
        adaptive_videos = [
            fmt
            for fmt in adaptive
            if _invidious_mime(fmt).startswith("video/") and _invidious_height(fmt)
        ]
        progressive_videos = [
            fmt
            for fmt in progressive
            if _invidious_mime(fmt).startswith("video/") and _invidious_height(fmt)
        ]
        audio_formats = [fmt for fmt in adaptive if _invidious_mime(fmt).startswith("audio/")]
        if not audio_formats:
            audio_formats = [fmt for fmt in progressive if _invidious_mime(fmt).startswith("audio/")]
        best_audio = max(
            audio_formats,
            key=lambda fmt: (1 if _invidious_is_m4a_audio(fmt) else 0, _invidious_bitrate(fmt)),
            default=None,
        )
        audio_size = _invidious_size(best_audio, float(duration)) if best_audio else None
        if best_audio is not None and audio_size is None:
            audio_size = int(128_000 / 8 * duration)
        max_source_height = max(
            (
                _invidious_height(fmt)
                for fmt in (*adaptive_videos, *progressive_videos)
            ),
            default=0,
        )
        options: list[dict[str, Any]] = []
        for height in sorted(set(allowed_qualities)):
            if height <= 0 or (max_source_height and height > max_source_height):
                continue
            exact_adaptive = [fmt for fmt in adaptive_videos if _invidious_height(fmt) == height]
            exact_progressive = [
                fmt for fmt in progressive_videos if _invidious_height(fmt) == height
            ]
            chosen: dict[str, Any] | None = None
            muxed = False
            if exact_adaptive:
                exact_adaptive.sort(
                    key=lambda fmt: (
                        1
                        if _invidious_mime(fmt) == "video/mp4"
                        and "avc1" in str(fmt.get("type") or "").lower()
                        else 0,
                        1 if _invidious_mime(fmt) == "video/mp4" else 0,
                        _invidious_bitrate(fmt),
                    ),
                    reverse=True,
                )
                chosen = exact_adaptive[0]
            elif exact_progressive:
                muxed = True
                exact_progressive.sort(
                    key=lambda fmt: (
                        1 if _invidious_mime(fmt) == "video/mp4" else 0,
                        _invidious_bitrate(fmt),
                    ),
                    reverse=True,
                )
                chosen = exact_progressive[0]
            if chosen is None:
                continue
            estimate = _invidious_size(chosen, float(duration))
            if estimate is not None and not muxed:
                estimate += audio_size or 0
            if estimate is not None and estimate <= 0:
                estimate = None
            options.append(
                {
                    "height": height,
                    "label": f"{height}p",
                    "estimate_bytes": estimate,
                    "ext": "mp4",
                }
            )
        audio_option = None
        if best_audio is not None:
            audio_option = {
                "label": INVIDIOUS_AUDIO_LABEL,
                "estimate_bytes": audio_size,
                "ext": "m4a",
            }
        return {
            "id": video_id,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "title": _clean(data.get("title") or "ویدیو", 100),
            "channel": _clean(data.get("author") or "", 60),
            "duration": duration,
            "thumbnail": f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
            "video_options": options,
            "audio_option": audio_option,
        }

    async def _download_invidious_stream(self, url: str, dest: Path, max_bytes: int) -> None:
        try:
            await self._fetch_stream(url, dest, max_bytes=max_bytes)
        except TooLargeError as exc:
            dest.unlink(missing_ok=True)
            raise ServiceError(
                "حجم فایل دانلودشده از سقف مجاز دانلود بیشتر است. کیفیت پایین‌تری انتخاب کنید."
            ) from exc
        except FetchError as exc:
            dest.unlink(missing_ok=True)
            raise ServiceError(
                "دریافت ویدیو از سرویس جایگزین یوتیوب ناموفق بود.",
                retryable=True,
                code="invidious_stream",
            ) from exc

    @staticmethod
    def _invidious_pick_video(
        data: dict[str, Any], requested_height: int
    ) -> tuple[dict[str, Any] | None, bool]:
        adaptive = [
            fmt
            for fmt in data.get("adaptiveFormats") or []
            if isinstance(fmt, dict) and fmt.get("url")
        ]
        progressive = [
            fmt for fmt in data.get("formatStreams") or [] if isinstance(fmt, dict) and fmt.get("url")
        ]

        def rank(fmt: dict[str, Any]) -> tuple[int, int, int]:
            return (
                1
                if _invidious_mime(fmt) == "video/mp4"
                and "avc1" in str(fmt.get("type") or "").lower()
                else 0,
                1 if _invidious_mime(fmt) == "video/mp4" else 0,
                _invidious_bitrate(fmt),
            )

        pools: tuple[tuple[list[dict[str, Any]], bool], ...] = (
            (
                [
                    fmt
                    for fmt in adaptive
                    if _invidious_mime(fmt).startswith("video/") and _invidious_height(fmt)
                ],
                False,
            ),
            (
                [
                    fmt
                    for fmt in progressive
                    if _invidious_mime(fmt).startswith("video/") and _invidious_height(fmt)
                ],
                True,
            ),
        )
        for pool, muxed in pools:
            exact = [fmt for fmt in pool if _invidious_height(fmt) == requested_height]
            if exact:
                return max(exact, key=rank), muxed
        for pool, muxed in pools:
            lower = [fmt for fmt in pool if _invidious_height(fmt) <= requested_height]
            if lower:
                best_height = max(_invidious_height(fmt) for fmt in lower)
                return max(
                    (fmt for fmt in lower if _invidious_height(fmt) == best_height), key=rank
                ), muxed
        for pool, muxed in pools:
            if pool:
                best_height = min(_invidious_height(fmt) for fmt in pool)
                return max(
                    (fmt for fmt in pool if _invidious_height(fmt) == best_height), key=rank
                ), muxed
        return None, False

    @staticmethod
    def _invidious_audio(data: dict[str, Any]) -> dict[str, Any] | None:
        formats = [
            fmt
            for fmt in data.get("adaptiveFormats") or []
            if isinstance(fmt, dict) and fmt.get("url") and _invidious_mime(fmt).startswith("audio/")
        ]
        if not formats:
            formats = [
                fmt
                for fmt in data.get("formatStreams") or []
                if isinstance(fmt, dict) and fmt.get("url") and _invidious_mime(fmt).startswith("audio/")
            ]
        return max(
            formats,
            key=lambda fmt: (1 if _invidious_is_m4a_audio(fmt) else 0, _invidious_bitrate(fmt)),
            default=None,
        )

    async def _invidious_download_once(
        self,
        data: dict[str, Any],
        video_id: str,
        dest_dir: Path,
        *,
        height: int | None,
        audio: bool,
        max_bytes: int,
    ) -> dict[str, Any]:
        if data.get("liveNow") or data.get("isUpcoming"):
            raise ServiceError("ویدیوهای زنده و پخش‌های زمان‌بندی‌شده پشتیبانی نمی‌شوند.")
        try:
            duration = float(data.get("lengthSeconds") or 0)
        except (TypeError, ValueError):
            duration = 0
        dest_dir.mkdir(parents=True, exist_ok=True)
        if audio:
            chosen = self._invidious_audio(data)
            if chosen is None:
                muxed_videos = [
                    fmt
                    for fmt in data.get("formatStreams") or []
                    if isinstance(fmt, dict)
                    and fmt.get("url")
                    and _invidious_mime(fmt).startswith("video/")
                ]
                if not muxed_videos:
                    raise ServiceError("صوت این ویدیو پیدا نشد.")
                source = max(
                    muxed_videos, key=lambda fmt: (_invidious_height(fmt), _invidious_bitrate(fmt))
                )
                estimate = _invidious_size(source, duration)
                if estimate is not None and estimate > max_bytes:
                    raise ServiceError(
                        "حجم فایل دانلودشده از سقف مجاز دانلود بیشتر است. کیفیت پایین‌تری انتخاب کنید."
                    )
                ext = "mp4" if _invidious_mime(source) == "video/mp4" else "webm"
                temp = dest_dir / f"{video_id}.source.{ext}"
                final = dest_dir / f"{video_id}.m4a"
                try:
                    await self._download_invidious_stream(str(source["url"]), temp, max_bytes)
                    await self._run_ffmpeg(
                        ["-i", str(temp), "-vn", "-c:a", "aac", "-b:a", "128k", str(final)]
                    )
                finally:
                    temp.unlink(missing_ok=True)
                return self._invidious_result(final, video_id, "audio", max_bytes)
            estimate = _invidious_size(chosen, duration)
            if estimate is not None and estimate > max_bytes:
                raise ServiceError(
                    "حجم فایل دانلودشده از سقف مجاز دانلود بیشتر است. کیفیت پایین‌تری انتخاب کنید."
                )
            is_m4a = _invidious_is_m4a_audio(chosen)
            temp = dest_dir / f"{video_id}.audio.{'m4a' if is_m4a else 'webm'}"
            final = dest_dir / f"{video_id}.m4a"
            try:
                await self._download_invidious_stream(str(chosen["url"]), temp, max_bytes)
                if is_m4a:
                    temp.replace(final)
                else:
                    await self._run_ffmpeg(["-i", str(temp), "-vn", "-c:a", "aac", "-b:a", "128k", str(final)])
            finally:
                if temp != final:
                    temp.unlink(missing_ok=True)
            return self._invidious_result(final, video_id, "audio", max_bytes)

        requested = int(height or 720)
        chosen_video, muxed = self._invidious_pick_video(data, requested)
        if chosen_video is None:
            raise ServiceError("قالب قابل دانلودی برای این ویدیو پیدا نشد.")
        chosen_audio = None if muxed else self._invidious_audio(data)
        estimate = _invidious_size(chosen_video, duration)
        audio_estimate = _invidious_size(chosen_audio, duration) if chosen_audio else 0
        if estimate is not None:
            total_estimate = estimate + (audio_estimate or 0)
            if total_estimate > max_bytes:
                raise ServiceError(
                    "حجم فایل دانلودشده از سقف مجاز دانلود بیشتر است. کیفیت پایین‌تری انتخاب کنید."
                )
        video_mime = _invidious_mime(chosen_video)
        video_ext = "mp4" if video_mime == "video/mp4" else "webm"
        video_temp = dest_dir / f"{video_id}.video.{video_ext}"
        final = dest_dir / f"{video_id}.mp4"
        audio_temp: Path | None = None
        try:
            await self._download_invidious_stream(str(chosen_video["url"]), video_temp, max_bytes)
            if muxed or chosen_audio is None:
                if video_ext == "mp4":
                    video_temp.replace(final)
                else:
                    await self._run_ffmpeg(
                        ["-i", str(video_temp), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", str(final)]
                    )
            else:
                audio_is_m4a = _invidious_is_m4a_audio(chosen_audio)
                audio_ext = "m4a" if audio_is_m4a else "webm"
                audio_temp = dest_dir / f"{video_id}.audio.{audio_ext}"
                await self._download_invidious_stream(str(chosen_audio["url"]), audio_temp, max_bytes)
                video_codec = ["-c:v", "copy"] if video_ext == "mp4" else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
                audio_codec = ["-c:a", "copy"] if audio_is_m4a else ["-c:a", "aac", "-b:a", "128k"]
                await self._run_ffmpeg(
                    ["-i", str(video_temp), "-i", str(audio_temp), *video_codec, *audio_codec, "-movflags", "+faststart", str(final)]
                )
        finally:
            video_temp.unlink(missing_ok=True)
            if audio_temp is not None:
                audio_temp.unlink(missing_ok=True)
        return self._invidious_result(final, video_id, "video", max_bytes)

    @staticmethod
    def _invidious_result(path: Path, video_id: str, kind: str, max_bytes: int) -> dict[str, Any]:
        if not path.is_file():
            raise ServiceError("فایل خروجی ویدیو ساخته نشد. دوباره تلاش کنید.", retryable=True)
        size = path.stat().st_size
        if size > max_bytes:
            path.unlink(missing_ok=True)
            raise ServiceError(
                "حجم فایل دانلودشده از سقف مجاز دانلود بیشتر است. کیفیت پایین‌تری انتخاب کنید."
            )
        if size <= 0:
            path.unlink(missing_ok=True)
            raise ServiceError("فایل خروجی خالی بود؛ دوباره تلاش کنید.", retryable=True)
        return {
            "path": path,
            "size": size,
            "title": video_id,
            "kind": kind,
            "ext": path.suffix.lstrip(".") or ("m4a" if kind == "audio" else "mp4"),
        }

    async def _invidious_download(
        self,
        video_id: str,
        dest_dir: Path,
        *,
        height: int | None,
        audio: bool,
        max_bytes: int,
    ) -> dict[str, Any]:
        last_error: ServiceError | None = None
        failed: set[str] = set()
        for _ in range(2):
            try:
                host, data = await self._invidious_video(video_id, exclude=failed)
            except ServiceError as exc:
                if last_error is None:
                    last_error = exc
                break
            try:
                return await self._invidious_download_once(
                    data, video_id, dest_dir, height=height, audio=audio, max_bytes=max_bytes
                )
            except ServiceError as exc:
                last_error = exc
                if exc.code != "invidious_stream":
                    raise
                failed.add(host)
                if self._invidious_host == host:
                    self._invidious_host = None
                    self._invidious_host_at = 0.0
        if last_error is not None:
            raise last_error
        raise ServiceError(
            "دریافت ویدیو از سرویس جایگزین یوتیوب ناموفق بود. کمی بعد دوباره تلاش کنید.",
            retryable=True,
        )

    async def search_videos(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        text = _clean(query, 150)
        if len(text) < 2:
            raise ServiceError("عبارت جستجو خیلی کوتاه است.")

        async def load() -> list[dict[str, Any]]:
            args = self._common_args() + [
                "--flat-playlist",
                "--dump-single-json",
                "--playlist-end",
                str(limit),
                f"ytsearch{limit}:{text}",
            ]
            try:
                code, stdout, stderr = await self._run_with_clients(args, timeout=45)
            except ServiceError as exc:
                if not exc.retryable:
                    raise
                fallback = await self._search_videos_fallback(text, limit)
                if fallback is None:
                    raise
                if not fallback:
                    raise ServiceError("نتیجه‌ای برای این جستجو پیدا نشد.") from exc
                return fallback
            if code != 0:
                raise self._friendly_error(stderr)
            try:
                data = json.loads(stdout)
            except ValueError as exc:
                raise ServiceError("پاسخ جستجوی یوتیوب قابل خواندن نبود.", retryable=True) from exc
            results: list[dict[str, Any]] = []
            for entry in data.get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                video_id = str(entry.get("id") or "")
                if not VIDEO_ID_RE.match(video_id):
                    continue
                thumbnails = entry.get("thumbnails") or []
                thumb = ""
                if thumbnails and isinstance(thumbnails[-1], dict):
                    thumb = str(thumbnails[-1].get("url") or "")
                results.append(
                    {
                        "id": video_id,
                        "title": _clean(entry.get("title") or "بدون عنوان", 100),
                        "url": f"https://www.youtube.com/watch?v={video_id}",
                        "channel": _clean(entry.get("channel") or entry.get("uploader") or "", 60),
                        "duration": entry.get("duration"),
                        "views": entry.get("view_count"),
                        "thumbnail": thumb or f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
                    }
                )
            if not results:
                raise ServiceError("نتیجه‌ای برای این جستجو پیدا نشد.")
            return results

        return await self.cache.get_or_load(f"yt:v:{text.lower()}:{limit}", 300, load)

    async def search_channels(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        text = _clean(query, 100)
        if len(text) < 2:
            raise ServiceError("عبارت جستجو خیلی کوتاه است.")

        async def load() -> list[dict[str, Any]]:
            fetcher = self.fetcher
            own = fetcher is None
            if own:
                fetcher = SafeFetcher(timeout=20)
                await fetcher.__aenter__()
            try:
                assert fetcher is not None
                url = (
                    "https://www.youtube.com/results?search_query="
                    + quote_plus(text)
                    + "&sp=EgIQAg%253D%253D"
                )
                _, status, _, body = await fetcher.fetch_bytes(
                    url, max_bytes=3_000_000, headers={"Accept-Language": "en-US,en;q=0.8"}
                )
            except FetchError as exc:
                raise ServiceError("جستجوی کانال در یوتیوب ناموفق بود. کمی بعد دوباره تلاش کنید.", retryable=True) from exc
            finally:
                if own and fetcher is not None:
                    await fetcher.close()
            if status != 200:
                raise ServiceError("یوتیوب پاسخ مناسبی به جستجوی کانال نداد.", retryable=True)
            html_text = body.decode("utf-8", errors="replace")
            match = re.search(
                r'(?:var ytInitialData|window\["ytInitialData"\])\s*=\s*(\{.+?\});</script>',
                html_text,
                re.DOTALL,
            )
            if not match:
                raise ServiceError("یوتیوب نتیجه‌ای برای جستجوی کانال برنگرداند.")
            try:
                data = json.loads(match.group(1))
            except ValueError as exc:
                raise ServiceError("پاسخ جستجوی کانال قابل خواندن نبود.", retryable=True) from exc
            channels: list[dict[str, Any]] = []
            seen: set[str] = set()

            def walk(node: Any) -> None:
                if len(channels) >= limit:
                    return
                if isinstance(node, dict):
                    renderer = node.get("channelRenderer")
                    if isinstance(renderer, dict):
                        channel_id = str(renderer.get("channelId") or "")
                        name = _text_value(renderer.get("title"))
                        if channel_id and channel_id not in seen:
                            seen.add(channel_id)
                            thumb = (
                                (((renderer.get("thumbnail") or {}).get("thumbnails") or [{}])[-1]).get("url")
                                if isinstance(renderer.get("thumbnail"), dict)
                                else ""
                            )
                            description = _text_value(renderer.get("descriptionSnippet"))
                            channels.append(
                                {
                                    "id": channel_id,
                                    "title": _clean(name or channel_id, 80),
                                    "url": f"https://www.youtube.com/channel/{channel_id}/videos",
                                    "handle": _clean(_text_value(renderer.get("subscriberCountText")), 40),
                                    "subscribers": _clean(_text_value(renderer.get("subscriberCountText")), 40),
                                    "videos": _clean(_text_value(renderer.get("videoCountText")), 40),
                                    "description": _clean(description, 100),
                                    "thumbnail": str(thumb or ""),
                                }
                            )
                    for value in node.values():
                        walk(value)
                elif isinstance(node, list):
                    for item in node:
                        walk(item)

            walk(data)
            if not channels:
                raise ServiceError("کانالی با این نام پیدا نشد.")
            return channels

        return await self.cache.get_or_load(f"yt:c:{text.lower()}:{limit}", 300, load)

    async def channel_recent(self, channel_input: str, limit: int = 10) -> dict[str, Any]:
        url = normalize_channel_input(channel_input)

        async def load() -> dict[str, Any]:
            args = self._common_args() + [
                "--flat-playlist",
                "--dump-single-json",
                "--playlist-end",
                str(limit),
                url,
            ]
            try:
                code, stdout, stderr = await self._run_with_clients(args, timeout=60)
            except ServiceError as exc:
                if not exc.retryable:
                    raise
                fallback = await self._html_channel_recent(url, limit)
                if fallback is None:
                    raise
                if not fallback["videos"]:
                    raise ServiceError("ویدیوی تازه‌ای در این کانال پیدا نشد یا کانال خصوصی است.") from exc
                return fallback
            if code != 0:
                raise self._friendly_error(stderr)
            try:
                data = json.loads(stdout)
            except ValueError as exc:
                raise ServiceError("پاسخ فهرست ویدیوهای کانال قابل خواندن نبود.", retryable=True) from exc
            name = _clean(data.get("channel") or data.get("uploader") or data.get("title") or "", 80)
            name = re.sub(r"\s*[-–]\s*(Videos|ویدیوها|ویدئوها)$", "", name, flags=re.IGNORECASE).strip()
            videos: list[dict[str, Any]] = []
            for entry in data.get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                video_id = str(entry.get("id") or "")
                if not VIDEO_ID_RE.match(video_id):
                    continue
                videos.append(
                    {
                        "id": video_id,
                        "title": _clean(entry.get("title") or "بدون عنوان", 100),
                        "url": f"https://www.youtube.com/watch?v={video_id}",
                        "channel": name,
                        "duration": entry.get("duration"),
                        "views": entry.get("view_count"),
                        "thumbnail": f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
                    }
                )
            if not videos:
                raise ServiceError("ویدیوی تازه‌ای در این کانال پیدا نشد یا کانال خصوصی است.")
            return {"channel": name or "کانال", "url": url, "videos": videos}

        return await self.cache.get_or_load(f"yt:r:{url}:{limit}", 300, load)

    async def video_formats(self, video_url: str, *, allowed_qualities: list[int], max_duration: int) -> dict[str, Any]:
        video_id = parse_video_id(video_url)
        if not video_id:
            raise ServiceError("نشانی ویدیو معتبر نیست.")
        canonical = f"https://www.youtube.com/watch?v={video_id}"

        async def load() -> dict[str, Any]:
            args = ["--dump-single-json", "--no-playlist", canonical]
            try:
                code, stdout, stderr = await self._run_with_clients(args, timeout=45)
                if code != 0:
                    raise self._friendly_error(stderr)
                try:
                    info = json.loads(stdout)
                except ValueError as exc:
                    raise ServiceError("اطلاعات ویدیو قابل خواندن نبود.", retryable=True) from exc
            except ServiceError as exc:
                if not exc.retryable:
                    raise
                data: dict[str, Any] | None = None
                try:
                    _, data = await self._invidious_video(video_id)
                except ServiceError as fallback:
                    if fallback.code != "invidious_unavailable":
                        raise
                    piped = await self._piped_video(video_id)
                    if piped is None:
                        raise exc from fallback
                    data = self._piped_to_invidious(video_id, piped)
                return self._invidious_info(
                    video_id, data, allowed_qualities=allowed_qualities, max_duration=max_duration
                )
            if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
                raise ServiceError("ویدیوهای زنده و پخش‌های زمان‌بندی‌شده پشتیبانی نمی‌شوند.")
            duration = info.get("duration")
            if not isinstance(duration, (int, float)) or duration <= 0:
                raise ServiceError("مدت این ویدیو نامشخص است و امکان دانلود آن نیست.")
            if max_duration and duration > max_duration:
                raise ServiceError("مدت این ویدیو از سقف مجاز بیشتر است.")
            raw_formats = [f for f in info.get("formats") or [] if isinstance(f, dict)]
            video_formats = [f for f in raw_formats if f.get("vcodec") not in (None, "none") and f.get("height")]
            audio_formats = [f for f in raw_formats if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")]
            best_audio = max(
                audio_formats,
                key=lambda f: (f.get("abr") or f.get("tbr") or 0, 1 if f.get("ext") == "m4a" else 0),
                default=None,
            )
            audio_measured = _estimate_size(best_audio, float(duration)) if best_audio else None
            audio_size = audio_measured if audio_measured is not None else int(128_000 / 8 * duration)
            max_source_height = max((int(f.get("height") or 0) for f in video_formats), default=0)
            options: list[dict[str, Any]] = []
            for height in sorted(set(allowed_qualities)):
                if height <= 0 or (max_source_height and height > max_source_height):
                    continue
                candidates = [f for f in video_formats if int(f.get("height") or 0) == height]
                if not candidates:
                    continue
                candidates.sort(
                    key=lambda f: (
                        1 if f.get("ext") == "mp4" else 0,
                        1 if f.get("acodec") not in (None, "none") else 0,
                        f.get("tbr") or 0,
                    ),
                    reverse=True,
                )
                chosen = candidates[0]
                estimate = _estimate_size(chosen, float(duration))
                if estimate is not None and chosen.get("acodec") in (None, "none"):
                    estimate += audio_size
                if estimate is not None and estimate <= 0:
                    estimate = None
                options.append(
                    {
                        "height": height,
                        "label": f"{height}p",
                        "estimate_bytes": estimate,
                        "ext": "mp4",
                    }
                )
            audio_option = None
            if best_audio is not None:
                audio_option = {"label": "صوت (M4A)", "estimate_bytes": audio_size, "ext": "m4a"}
            return {
                "id": video_id,
                "url": canonical,
                "title": _clean(info.get("title") or "ویدیو", 100),
                "channel": _clean(info.get("channel") or info.get("uploader") or "", 60),
                "duration": int(duration),
                "thumbnail": f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
                "video_options": options,
                "audio_option": audio_option,
            }

        return await self.cache.get_or_load(f"yt:f:{video_id}:{max_duration}", 180, load)

    async def download(
        self,
        video_url: str,
        dest_dir: Path,
        *,
        height: int | None = None,
        audio: bool = False,
        max_bytes: int,
    ) -> dict[str, Any]:
        video_id = parse_video_id(video_url)
        if not video_id:
            raise ServiceError("نشانی ویدیو معتبر نیست.")
        dest_dir.mkdir(parents=True, exist_ok=True)
        output_template = str(dest_dir / f"{video_id}.%(ext)s")
        args = ["--no-playlist", "--restrict-filenames", "-o", output_template]
        if audio:
            args += [
                "-f",
                "bestaudio[ext=m4a]/bestaudio",
                "--extract-audio",
                "--audio-format",
                "m4a",
                "--audio-quality",
                "0",
                "--print",
                "after_move:filepath",
            ]
        else:
            limit = int(height or 720)
            args += [
                "-f",
                (
                    f"bestvideo[height<= {limit}][ext=mp4]+bestaudio[ext=m4a]/"
                    f"bestvideo[height<={limit}]+bestaudio/"
                    f"best[height<={limit}][ext=mp4]/best[height<={limit}]/best"
                ).replace(" ", ""),
                "--merge-output-format",
                "mp4",
                "--print",
                "after_move:filepath",
            ]
        args.append(f"https://www.youtube.com/watch?v={video_id}")
        try:
            code, stdout, stderr = await self._run_with_clients(args, timeout=240)
            if code != 0:
                raise self._friendly_error(stderr)
        except ServiceError as exc:
            if not exc.retryable:
                raise
            try:
                return await self._invidious_download(
                    video_id, dest_dir, height=height, audio=audio, max_bytes=max_bytes
                )
            except ServiceError as fallback:
                if fallback.code not in {"invidious_unavailable", "invidious_stream"}:
                    raise
                piped = await self._piped_video(video_id)
                if piped is not None:
                    try:
                        return await self._invidious_download_once(
                            self._piped_to_invidious(video_id, piped),
                            video_id,
                            dest_dir,
                            height=height,
                            audio=audio,
                            max_bytes=max_bytes,
                        )
                    except ServiceError as piped_error:
                        if piped_error.code != "invidious_stream":
                            raise
                if fallback.code == "invidious_unavailable":
                    raise exc from fallback
                raise
        paths = [line.strip() for line in stdout.splitlines() if line.strip()]
        result_path: Path | None = None
        for line in reversed(paths):
            candidate = Path(line)
            if candidate.is_file():
                result_path = candidate
                break
        if result_path is None:
            found = sorted(
                (p for p in dest_dir.glob(f"{video_id}.*") if p.is_file() and p.suffix != ".part"),
                key=lambda p: p.stat().st_size,
                reverse=True,
            )
            result_path = found[0] if found else None
        if result_path is None or not result_path.is_file():
            raise ServiceError("فایل خروجی ویدیو ساخته نشد. دوباره تلاش کنید.", retryable=True)
        size = result_path.stat().st_size
        if size > max_bytes:
            result_path.unlink(missing_ok=True)
            raise ServiceError(
                "حجم فایل دانلودشده از سقف مجاز دانلود بیشتر است. کیفیت پایین‌تری انتخاب کنید."
            )
        if size <= 0:
            result_path.unlink(missing_ok=True)
            raise ServiceError("فایل خروجی خالی بود؛ دوباره تلاش کنید.", retryable=True)
        return {
            "path": result_path,
            "size": size,
            "title": video_id,
            "kind": "audio" if audio else "video",
            "ext": result_path.suffix.lstrip(".") or ("m4a" if audio else "mp4"),
        }


def make_temp_dir(root: Path, prefix: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=root))
