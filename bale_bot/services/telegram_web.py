from __future__ import annotations

import re
from typing import Any

from bs4 import BeautifulSoup

from ..cache import TTLCache
from ..http import FetchError, SafeFetcher, TooLargeError
from .errors import ServiceError

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
POST_RE = re.compile(r"^https?://t\.me/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})/(\d+)")


def parse_channel_input(value: str) -> tuple[str, int | None]:
    text = (value or "").strip()
    match = POST_RE.match(text)
    if match:
        return match.group(1), int(match.group(2))
    cleaned = text
    for prefix in ("https://", "http://"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
    if cleaned.startswith("t.me/"):
        cleaned = cleaned[5:]
    if cleaned.startswith("s/"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if cleaned.startswith("@"):
        cleaned = cleaned[1:]
    if not USERNAME_RE.match(cleaned):
        raise ServiceError("نام کاربری کانال عمومی تلگرام معتبر نیست. نمونه: @channel")
    return cleaned, None


class TelegramWebService:
    def __init__(self, cache: TTLCache, fetcher: SafeFetcher) -> None:
        self.cache = cache
        self.fetcher = fetcher

    async def recent_posts(self, channel_input: str, limit: int = 8) -> dict[str, Any]:
        username, before = parse_channel_input(channel_input)

        async def load() -> dict[str, Any]:
            url = f"https://t.me/s/{username}"
            if before:
                url += f"?before={before}"
            try:
                final_url, status, _, body = await self.fetcher.fetch_bytes(
                    url, max_bytes=4_000_000, headers={"Accept-Language": "en-US,en;q=0.8"}
                )
            except TooLargeError as exc:
                raise ServiceError("حجم صفحه کانال بیش از حد مجاز است.") from exc
            except FetchError as exc:
                raise ServiceError(exc.message, retryable=exc.retryable) from exc
            if status == 404:
                raise ServiceError("کانال عمومی پیدا نشد یا پیش‌نمایش وب آن غیرفعال است.")
            if status >= 400:
                raise ServiceError(f"تلگرام خطای {status} برگرداند.", retryable=status >= 500 or status == 429)
            html_text = body.decode("utf-8", errors="replace")
            soup = BeautifulSoup(html_text, "html.parser")
            title_node = soup.select_one(".tgme_channel_info_header_title") or soup.select_one(".tgme_page_title")
            channel_title = " ".join(title_node.get_text(" ", strip=True).split()) if title_node else f"@{username}"
            posts: list[dict[str, Any]] = []
            nodes = soup.select("div.tgme_widget_message")
            for node in nodes:
                post_id = str(node.get("data-post") or "").split("/")[-1]
                if not post_id.isdigit():
                    continue
                text_node = node.select_one(".tgme_widget_message_text")
                text = ""
                if text_node:
                    for br in text_node.find_all("br"):
                        br.replace_with("\n")
                    raw_text = text_node.get_text("", strip=False).replace("\xa0", " ")
                    lines = [" ".join(line.split()) for line in raw_text.splitlines()]
                    text = "\n".join(line for line in lines if line)
                media: list[dict[str, Any]] = []
                photo = node.select_one(".tgme_widget_message_photo_wrap")
                if photo:
                    style = str(photo.get("style") or "")
                    match = re.search(r"background-image\s*:\s*url\(['\"]?([^'\")]+)['\"]?\)", style)
                    if match:
                        media.append({"type": "photo", "url": match.group(1)})
                video = node.select_one("video.tgme_widget_message_video")
                if video and video.get("src"):
                    media.append({"type": "video", "url": str(video.get("src"))})
                if video:
                    poster = node.select_one(".tgme_widget_message_video_thumb")
                    if poster:
                        style = str(poster.get("style") or "")
                        match = re.search(r"background-image\s*:\s*url\(['\"]?([^'\")]+)['\"]?\)", style)
                        if match:
                            media.append({"type": "poster", "url": match.group(1)})
                time_node = node.select_one("time[datetime]")
                date = str(time_node.get("datetime")) if time_node else ""
                if text or any(item["type"] in {"photo", "video"} for item in media):
                    posts.append(
                        {
                            "id": post_id,
                            "url": f"https://t.me/{username}/{post_id}",
                            "text": text[:3500],
                            "date": date,
                            "media": media[:3],
                        }
                    )
            posts = posts[-max(1, limit):]
            posts.reverse()
            if not posts:
                raise ServiceError("پست عمومی قابل نمایشی در این کانال پیدا نشد.")
            return {"username": username, "title": channel_title, "url": final_url, "posts": posts}

        return await self.cache.get_or_load(f"tg:{username}:{before}:{limit}", 120, load)
