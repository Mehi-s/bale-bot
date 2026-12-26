from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit, urlunsplit

from ..cache import TTLCache
from ..config import Config
from ..http import FetchError, SafeFetcher
from .errors import ServiceError

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_CLIENT_ATTEMPTS: tuple[str | None, ...] = (
    "tv",
    "tv_samsung",
    "tv_downgraded",
    "web_embedded",
    "android_vr",
    "ios",
    "visionos",
    "ios_producer",
    "android",
    "mweb",
    "web_safari",
    None,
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


def _clean(text: Any, limit: int = 120) -> str:
    value = " ".join(str(text or "").split())
    return value[:limit]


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


class YoutubeService:
    def __init__(self, config: Config, cache: TTLCache, fetcher: SafeFetcher | None = None) -> None:
        self.config = config
        self.cache = cache
        self.fetcher = fetcher
        self._cookies_file: Path | None = None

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
        if error.code == "bot_check":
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
            code, stdout, stderr = await self._run(args, timeout=45)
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
                        title = renderer.get("title") or {}
                        runs = title.get("runs") if isinstance(title, dict) else None
                        name = ""
                        if runs and isinstance(runs[0], dict):
                            name = str(runs[0].get("text") or "")
                        elif isinstance(title, dict):
                            name = str(title.get("simpleText") or "")
                        if channel_id and channel_id not in seen:
                            seen.add(channel_id)
                            thumb = (
                                (((renderer.get("thumbnail") or {}).get("thumbnails") or [{}])[-1]).get("url")
                                if isinstance(renderer.get("thumbnail"), dict)
                                else ""
                            )
                            description = ""
                            desc_node = renderer.get("descriptionSnippet")
                            if isinstance(desc_node, dict) and desc_node.get("runs"):
                                description = "".join(str(run.get("text") or "") for run in desc_node["runs"] if isinstance(run, dict))
                            channels.append(
                                {
                                    "id": channel_id,
                                    "title": _clean(name or channel_id, 80),
                                    "url": f"https://www.youtube.com/channel/{channel_id}/videos",
                                    "handle": _clean(renderer.get("subscriberCountText", {}).get("simpleText", "") if isinstance(renderer.get("subscriberCountText"), dict) else "", 40),
                                    "description": _clean(description, 100),
                                    "thumbnail": str(thumb or ""),
                                    "subscribers": _clean(
                                        (renderer.get("videoCountText") or {}).get("simpleText", "")
                                        if isinstance(renderer.get("videoCountText"), dict)
                                        else "",
                                        40,
                                    ),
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
            code, stdout, stderr = await self._run(args, timeout=60)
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
            code, stdout, stderr = await self._run_with_clients(args, timeout=45)
            if code != 0:
                raise self._friendly_error(stderr)
            try:
                info = json.loads(stdout)
            except ValueError as exc:
                raise ServiceError("اطلاعات ویدیو قابل خواندن نبود.", retryable=True) from exc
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
        code, stdout, stderr = await self._run_with_clients(args, timeout=240)
        if code != 0:
            raise self._friendly_error(stderr)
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
                "حجم فایل دانلودشده از سقف ارسال در بله بیشتر است. کیفیت پایین‌تری انتخاب کنید."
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
