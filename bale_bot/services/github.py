from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus, unquote

from ..cache import TTLCache
from ..config import Config
from ..http import FetchError, SafeFetcher, TooLargeError
from .errors import ServiceError

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
GITHUB_URL_RE = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/(?P<rest>.+)$", re.IGNORECASE)
GITHUB_SSH_RE = re.compile(r"^git@github\.com:(?P<rest>[^\s]+)$", re.IGNORECASE)
API = "https://api.github.com"
REPO_INPUT_ERROR_LINK = "نام مخزن باید به شکل owner/repo باشد یا نشانی کامل github.com. مثال: https://github.com/python/cpython"


def _validate_repo_value(value: str) -> str:
    text = (value or "").strip().strip("/")
    if not REPO_RE.match(text) or text.startswith(".") or "/.." in text:
        raise ServiceError(REPO_INPUT_ERROR_LINK)
    return text


def parse_github_input(value: str) -> dict[str, Any]:
    text = (value or "").strip()
    if not text:
        raise ServiceError(REPO_INPUT_ERROR_LINK)
    ssh_match = GITHUB_SSH_RE.match(text)
    url_match = GITHUB_URL_RE.match(text) if not ssh_match else None
    if not ssh_match and not url_match:
        return {"repo": _validate_repo_value(text), "view": "repo", "tag": None, "path": ""}
    rest = (ssh_match or url_match).group("rest")
    rest = rest.split("?")[0].split("#")[0]
    parts = [part for part in rest.replace("\\", "/").split("/") if part]
    if len(parts) < 2:
        raise ServiceError(REPO_INPUT_ERROR_LINK)
    repo_part = parts[1]
    if repo_part.lower().endswith(".git"):
        repo_part = repo_part[:-4]
    repo = _validate_repo_value(f"{parts[0]}/{repo_part}")
    view = "repo"
    tag: str | None = None
    path = ""
    tail = parts[2:]
    if tail:
        section = tail[0]
        if section == "releases":
            if len(tail) >= 3 and tail[1] == "tag":
                tag = unquote("/".join(tail[2:])).strip()
                if not tag or ".." in tag or "\\" in tag:
                    raise ServiceError("برچسب نسخه در نشانی گیت‌هاب معتبر نیست.")
                view = "release"
            else:
                view = "releases"
        elif section in {"tree", "blob"}:
            view = "browse"
            path = "/".join(unquote(piece) for piece in tail[2:])
            if ".." in path.split("/") or "\\" in path:
                raise ServiceError("مسیر داخل مخزن معتبر نیست.")
    return {"repo": repo, "view": view, "tag": tag, "path": path}


class GithubService:
    def __init__(self, config: Config, cache: TTLCache, fetcher: SafeFetcher) -> None:
        self.config = config
        self.cache = cache
        self.fetcher = fetcher

    def _headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bale-hub-bot",
        }
        if self.config.github_token:
            headers["Authorization"] = f"Bearer {self.config.github_token}"
        return headers

    async def _get(self, path: str, *, max_bytes: int = 3_000_000, accept: str = "application/vnd.github+json") -> Any:
        url = path if path.startswith("https://") else API + path
        try:
            _, status, _, body = await self.fetcher.fetch_bytes(url, max_bytes=max_bytes, headers=self._headers(accept))
        except FetchError as exc:
            raise ServiceError("ارتباط با گیت‌هاب برقرار نشد. کمی بعد دوباره تلاش کنید.", retryable=True) from exc
        if status == 403 and "rate limit" in body.decode("utf-8", errors="ignore").lower():
            raise ServiceError("سقف درخواست‌های گیت‌هاب پر شده است. کمی بعد دوباره تلاش کنید.", retryable=True)
        if status == 404:
            raise ServiceError("مخزن یا مورد درخواستی در گیت‌هاب پیدا نشد.")
        if status == 401:
            raise ServiceError("دسترسی سرویس گیت‌هاب پیکربندی نشده یا معتبر نیست.")
        if status == 422:
            raise ServiceError("عبارت جستجوی گیت‌هاب معتبر نیست.")
        if status >= 400:
            raise ServiceError(f"سرویس گیت‌هاب خطای {status} برگرداند.", retryable=status >= 500 or status == 429)
        import json

        try:
            return json.loads(body.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise ServiceError("پاسخ گیت‌هاب قابل خواندن نبود.", retryable=True) from exc

    async def search_repositories(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        text = " ".join((query or "").split())[:150]
        if len(text) < 2:
            raise ServiceError("عبارت جستجو خیلی کوتاه است.")

        async def load() -> list[dict[str, Any]]:
            data = await self._get(f"/search/repositories?q={quote_plus(text)}&sort=stars&order=desc&per_page={limit}")
            results: list[dict[str, Any]] = []
            for item in (data.get("items") or [])[:limit]:
                if not isinstance(item, dict) or not REPO_RE.match(str(item.get("full_name") or "")):
                    continue
                results.append(
                    {
                        "full_name": item["full_name"],
                        "description": " ".join(str(item.get("description") or "").split())[:180],
                        "stars": int(item.get("stargazers_count") or 0),
                        "language": str(item.get("language") or "نامشخص"),
                        "url": str(item.get("html_url") or f"https://github.com/{item['full_name']}"),
                        "branch": str(item.get("default_branch") or "main"),
                        "updated_at": str(item.get("pushed_at") or item.get("updated_at") or ""),
                    }
                )
            if not results:
                raise ServiceError("مخزنی با این مشخصات پیدا نشد.")
            return results

        return await self.cache.get_or_load(f"gh:search:{text.lower()}:{limit}", 300, load)

    def _validate(self, repo: str) -> str:
        return parse_github_input(repo)["repo"]

    async def repo_info(self, repo: str) -> dict[str, Any]:
        full_name = self._validate(repo)

        async def load() -> dict[str, Any]:
            data = await self._get(f"/repos/{full_name}")
            return {
                "full_name": data.get("full_name") or full_name,
                "description": " ".join(str(data.get("description") or "بدون توضیح").split())[:250],
                "stars": int(data.get("stargazers_count") or 0),
                "forks": int(data.get("forks_count") or 0),
                "issues": int(data.get("open_issues_count") or 0),
                "language": data.get("language") or "نامشخص",
                "license": (data.get("license") or {}).get("spdx_id") or "نامشخص",
                "branch": data.get("default_branch") or "main",
                "size_kb": int(data.get("size") or 0),
                "updated_at": data.get("pushed_at") or data.get("updated_at") or "",
                "url": data.get("html_url") or f"https://github.com/{full_name}",
            }

        return await self.cache.get_or_load(f"gh:repo:{full_name.lower()}", 180, load)

    async def list_dir(self, repo: str, path: str = "") -> list[dict[str, Any]]:
        full_name = self._validate(repo)
        safe_path = "/".join(segment for segment in (path or "").split("/") if segment)
        if ".." in safe_path.split("/") or "\\" in safe_path:
            raise ServiceError("مسیر داخل مخزن معتبر نیست.")
        encoded = quote(safe_path, safe="")
        data = await self._get(f"/repos/{full_name}/contents/{encoded}")
        if isinstance(data, dict):
            # A single file path was requested; present it as one entry.
            data = [data]
        if not isinstance(data, list):
            raise ServiceError("فهرست پوشه مخزن قابل خواندن نبود.")
        entries: list[dict[str, Any]] = []
        for item in data[:60]:
            if not isinstance(item, dict):
                continue
            entries.append(
                {
                    "name": str(item.get("name") or ""),
                    "type": str(item.get("type") or "file"),
                    "path": str(item.get("path") or ""),
                    "size": int(item.get("size") or 0),
                    "download_url": item.get("download_url"),
                }
            )
        return entries

    async def list_releases(self, repo: str, limit: int = 6) -> list[dict[str, Any]]:
        full_name = self._validate(repo)
        data = await self._get(f"/repos/{full_name}/releases?per_page={limit}")
        releases: list[dict[str, Any]] = []
        for item in (data if isinstance(data, list) else [])[:limit]:
            if not isinstance(item, dict):
                continue
            assets = []
            for asset in (item.get("assets") or [])[:12]:
                if not isinstance(asset, dict):
                    continue
                assets.append(
                    {
                        "id": int(asset.get("id") or 0),
                        "name": str(asset.get("name") or "asset"),
                        "size": int(asset.get("size") or 0),
                        "download_url": str(asset.get("browser_download_url") or ""),
                        "content_type": str(asset.get("content_type") or ""),
                    }
                )
            releases.append(
                {
                    "tag": str(item.get("tag_name") or "بدون برچسب"),
                    "name": str(item.get("name") or item.get("tag_name") or ""),
                    "prerelease": bool(item.get("prerelease")),
                    "published_at": str(item.get("published_at") or ""),
                    "body": " ".join(str(item.get("body") or "").split())[:200],
                    "assets": assets,
                }
            )
        return releases

    async def archive_url(self, repo: str, ref: str | None = None) -> str:
        info = await self.repo_info(repo)
        full_name = self._validate(repo)
        branch = (ref or info["branch"] or "main").replace(" ", "")
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,150}", branch) or ".." in branch:
            raise ServiceError("نام شاخه یا نسخه معتبر نیست.")
        return f"https://codeload.github.com/{full_name}/zip/refs/heads/{quote(branch, safe='/')}"

    async def download_archive(self, repo: str, ref: str | None, dest_dir: Path, max_bytes: int) -> dict[str, Any]:
        url = await self.archive_url(repo, ref)
        info = await self.repo_info(repo)
        dest = dest_dir / (self._validate(repo).replace("/", "-") + ".zip")
        try:
            result = await self.fetcher.download_to(url, dest, max_bytes=max_bytes, headers={"User-Agent": "bale-hub-bot"})
        except TooLargeError as exc:
            raise ServiceError("حجم آرشیو مخزن از سقف مجاز دانلود بیشتر است.") from exc
        except FetchError as exc:
            raise ServiceError(exc.message, retryable=exc.retryable) from exc
        return {"path": result.path, "size": result.size, "filename": f"{info['full_name'].replace('/', '-')}-{ref or info['branch']}.zip", "title": info["full_name"]}

    async def download_asset(self, repo: str, tag: str, asset_name: str, dest_dir: Path, max_bytes: int) -> dict[str, Any]:
        full_name = self._validate(repo)
        releases = await self.list_releases(full_name, limit=10)
        target = None
        for release in releases:
            if release["tag"] == tag:
                for asset in release["assets"]:
                    if asset["name"] == asset_name:
                        target = asset
                        break
        if target is None or not target.get("download_url"):
            raise ServiceError("فایل موردنظر در نسخه‌های این مخزن پیدا نشد.")
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", asset_name)[:100] or "asset.bin"
        dest = dest_dir / safe_name
        try:
            result = await self.fetcher.download_to(
                target["download_url"], dest, max_bytes=max_bytes, headers={"Accept": "application/octet-stream", "User-Agent": "bale-hub-bot"}
            )
        except TooLargeError as exc:
            raise ServiceError("حجم فایل انتخاب‌شده از سقف مجاز دانلود بیشتر است.") from exc
        except FetchError as exc:
            raise ServiceError(exc.message, retryable=exc.retryable) from exc
        return {"path": result.path, "size": result.size, "filename": safe_name, "title": f"{full_name} {tag}"}
