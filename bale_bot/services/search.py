from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit

from ..cache import TTLCache
from ..config import Config
from ..http import FetchError, SafeFetcher
from .errors import ServiceError

DDGS_BACKENDS = ("brave", "duckduckgo", "mojeek", "startpage", "yahoo", "wikipedia")
_TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid"}


def _dedupe_key(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_PARAMS
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def _merge_results(groups: list[list[dict[str, str]]], limit: int) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            url = str(item.get("url") or "")
            if not (url.startswith("https://") or url.startswith("http://")):
                continue
            key = _dedupe_key(url)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
            if len(merged) >= limit:
                return merged
    return merged


class SearchService:
    def __init__(self, config: Config, cache: TTLCache, fetcher: SafeFetcher) -> None:
        self.config = config
        self.cache = cache
        self.fetcher = fetcher

    def provider_name(self) -> str:
        return "Google" if self.config.google_api_key and self.config.google_cse_id else "خودکار"

    async def search(self, query: str, limit: int = 8) -> list[dict[str, str]]:
        text = " ".join((query or "").split())[:200]
        if len(text) < 2:
            raise ServiceError("عبارت جستجو خیلی کوتاه است.")

        async def load() -> list[dict[str, str]]:
            groups: list[list[dict[str, str]]] = []
            if self.config.google_api_key and self.config.google_cse_id:
                try:
                    results = await self._google(text, limit)
                    if results:
                        groups.append(results)
                except (FetchError, ServiceError):
                    pass
            if sum(len(group) for group in groups) < limit:
                try:
                    results = await self._ddgs(text, limit)
                    if results:
                        groups.append(results)
                except Exception:  # ddgs raises several unrelated error types
                    pass
            if sum(len(group) for group in groups) < limit:
                try:
                    results = await self._bing_rss(text, limit)
                    if results:
                        groups.append(results)
                except (FetchError, ServiceError, ET.ParseError):
                    pass
            merged = _merge_results(groups, limit)
            if merged:
                return merged
            raise ServiceError("جستجوی وب در حال حاضر نتیجه‌ای برنگرداند. کمی بعد دوباره تلاش کنید.", retryable=True)

        return await self.cache.get_or_load(f"web:{text.lower()}:{limit}", 300, load)

    async def _google(self, query: str, limit: int) -> list[dict[str, str]]:
        params = {
            "key": self.config.google_api_key or "",
            "cx": self.config.google_cse_id or "",
            "q": query,
            "num": str(min(10, max(1, limit))),
            "safe": "active",
        }
        # Query string carries the API key; build URL explicitly so it is never logged as params dict.
        url = "https://www.googleapis.com/customsearch/v1?" + urlencode(params)
        data = await self.fetcher.fetch_json(url, max_bytes=1_500_000)
        results: list[dict[str, str]] = []
        for item in (data.get("items") or [])[:limit]:
            if not isinstance(item, dict):
                continue
            link = str(item.get("link") or "")
            if not (link.startswith("https://") or link.startswith("http://")):
                continue
            results.append(
                {
                    "title": " ".join(str(item.get("title") or "").split())[:120] or link,
                    "url": link,
                    "snippet": " ".join(str(item.get("snippet") or "").split())[:220],
                    "source": "Google",
                }
            )
        if not results:
            raise ServiceError("جستجوی گوگل نتیجه‌ای پیدا نکرد.")
        return results

    async def _ddgs(self, query: str, limit: int) -> list[dict[str, str]]:
        async def run_backend(backend: str) -> list[dict[str, str]]:
            def run() -> list[dict[str, str]]:
                from ddgs import DDGS

                rows = DDGS(timeout=12).text(
                    query, max_results=limit, safesearch="moderate", backend=backend
                )
                return list(rows or [])

            rows = await asyncio.wait_for(asyncio.to_thread(run), timeout=18)
            results: list[dict[str, str]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                link = str(row.get("href") or row.get("url") or "")
                if not (link.startswith("https://") or link.startswith("http://")):
                    continue
                results.append(
                    {
                        "title": " ".join(str(row.get("title") or "").split())[:120] or link,
                        "url": link,
                        "snippet": " ".join(str(row.get("body") or row.get("snippet") or "").split())[:220],
                        "source": "Web",
                    }
                )
            return results[:limit]

        outcomes = await asyncio.gather(
            *(run_backend(backend) for backend in DDGS_BACKENDS), return_exceptions=True
        )
        groups = [outcome for outcome in outcomes if isinstance(outcome, list)]
        return _merge_results(groups, limit)

    async def _bing_rss(self, query: str, limit: int) -> list[dict[str, str]]:
        url = f"https://www.bing.com/search?format=rss&q={quote_plus(query)}&count={min(limit, 10)}"
        _, _, _, body = await self.fetcher.fetch_bytes(url, max_bytes=1_000_000)
        root = ET.fromstring(body)
        results: list[dict[str, str]] = []
        for item in root.iter("item"):
            title = " ".join((item.findtext("title") or "").split())[:120]
            link = (item.findtext("link") or "").strip()
            description = " ".join(re.sub(r"<[^>]+>", " ", item.findtext("description") or "").split())[:220]
            if not (link.startswith("https://") or link.startswith("http://")):
                continue
            results.append({"title": title or link, "url": link, "snippet": description, "source": "Bing"})
            if len(results) >= limit:
                break
        return results
