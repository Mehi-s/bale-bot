from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from ..cache import TTLCache
from ..http import FetchError, SafeFetcher, TooLargeError
from .errors import ServiceError

MAX_PAGE_BYTES = 4_000_000
MAX_TEXT_CHARS = 120_000


def _decode(body: bytes, content_type: str) -> str:
    charset = "utf-8"
    match = re.search(r"charset=([\w\-]+)", content_type or "", re.IGNORECASE)
    if match:
        charset = match.group(1)
    else:
        meta = re.search(rb'charset=["\']?([\w\-]+)', body[:4096], re.IGNORECASE)
        if meta:
            try:
                charset = meta.group(1).decode("ascii")
            except UnicodeDecodeError:
                charset = "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


class ReaderService:
    def __init__(self, cache: TTLCache, fetcher: SafeFetcher) -> None:
        self.cache = cache
        self.fetcher = fetcher

    async def read(self, url: str) -> dict[str, Any]:
        target = (url or "").strip()
        if not target.startswith(("http://", "https://")):
            raise ServiceError("نشانی صفحه باید با http یا https شروع شود.")

        async def load() -> dict[str, Any]:
            try:
                final_url, status, headers, body = await self.fetcher.fetch_bytes(
                    target,
                    max_bytes=MAX_PAGE_BYTES,
                    headers={"Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5"},
                )
            except TooLargeError as exc:
                raise ServiceError("حجم صفحه وب بیش از سقف مجاز است.") from exc
            except FetchError as exc:
                raise ServiceError(exc.message, retryable=exc.retryable) from exc
            if status >= 400:
                raise ServiceError(f"صفحه مقصد خطای {status} برگرداند.", retryable=status >= 500 or status == 429)
            content_type = headers.get("Content-Type", "text/html")
            if not any(kind in content_type.lower() for kind in ("text/", "html", "xml", "json")):
                raise ServiceError("این نشانی یک صفحه متنی نیست. برای فایل از گزینه دانلود فایل استفاده کنید.")
            if content_type.lower().startswith("text/plain") or content_type.lower().startswith("application/json"):
                text = _decode(body, content_type)
                title = urlsplit(final_url).hostname or "سند"
                raw_html = "<pre>" + text.replace("&", "&amp;").replace("<", "&lt;") + "</pre>"
                return {"url": final_url, "title": title, "text": text.strip()[:MAX_TEXT_CHARS], "html": raw_html[:MAX_TEXT_CHARS * 2]}
            soup = BeautifulSoup(_decode(body, content_type), "html.parser")
            title = " ".join((soup.title.get_text(" ", strip=True) if soup.title else "")[:150].split()) or urlsplit(final_url).hostname or "صفحه وب"
            for tag in soup(["script", "style", "noscript", "svg", "canvas", "form", "nav", "footer", "header", "aside", "iframe"]):
                tag.decompose()
            root = soup.find("article") or soup.find("main") or soup.body or soup
            lines: list[str] = []
            for element in root.find_all(["h1", "h2", "h3", "h4", "p", "li", "pre", "blockquote", "td"]):
                text = " ".join(element.get_text(" ", strip=True).split())
                if len(text) < 2:
                    continue
                if element.name in {"h1", "h2", "h3", "h4"}:
                    lines.append("\n## " + text)
                elif element.name == "li":
                    lines.append("• " + text)
                else:
                    lines.append(text)
            text = "\n".join(lines).strip()
            if not text:
                text = " ".join(root.get_text(" ", strip=True).split())
            if not text:
                raise ServiceError("متن قابل خواندنی در این صفحه پیدا نشد.")
            return {"url": final_url, "title": title, "text": text[:MAX_TEXT_CHARS]}
        return await self.cache.get_or_load(f"read:{target}", 300, load)
