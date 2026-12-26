from __future__ import annotations

import asyncio
import base64
import json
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
SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,254}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,150}$")
ADMIN_FILE_MAX_BYTES = 512 * 1024
ADMIN_SECRET_MAX_BYTES = 48 * 1024
ADMIN_TOKEN_MISSING = "توکن مدیریت گیت‌هاب ثبت نشده است. سکرت BOT_GITHUB_TOKEN را با دسترسی مخزن، Actions و سکرت‌ها تنظیم کنید."
ADMIN_SECRETS_TOKEN_MISSING = (
    "توکن مدیریت سکرت‌ها ثبت نشده است. سکرت BOT_GITHUB_TOKEN را با دسترسی Secrets تنظیم کنید."
)


def normalize_repo_path(value: str, *, allow_empty: bool = False) -> str:
    raw = (value or "").strip().strip("/")
    if not raw:
        if allow_empty:
            return ""
        raise ServiceError("مسیر فایل معتبر نیست.")
    if "\\" in raw or len(raw) > 300 or any(ord(ch) < 32 for ch in raw):
        raise ServiceError("مسیر فایل معتبر نیست.")
    parts = raw.split("/")
    if any(part in {"", ".", "..", ".git"} for part in parts):
        raise ServiceError("مسیر فایل معتبر نیست.")
    return "/".join(parts)


def validate_secret_name(name: str) -> str:
    text = (name or "").strip()
    if not SECRET_NAME_RE.match(text) or text.upper().startswith("GITHUB_"):
        raise ServiceError("نام سکرت باید با حرف یا _ شروع شود و فقط شامل حروف انگلیسی، عدد و _ باشد؛ شروع با GITHUB_ مجاز نیست.")
    return text


def validate_branch(value: str) -> str:
    text = (value or "").strip()
    if not BRANCH_RE.match(text) or text.startswith("/") or text.endswith("/") or ".." in text or "//" in text:
        raise ServiceError("نام شاخه معتبر نیست.")
    return text


def encrypt_secret_value(public_key: str, value: str) -> str:
    try:
        from nacl import encoding, public
    except ImportError as exc:  # pragma: no cover - dependency is pinned in requirements
        raise ServiceError("کتابخانه رمزنگاری سکرت‌ها نصب نیست.", code="crypto") from exc
    try:
        key = public.PublicKey(public_key.encode("ascii"), encoding.Base64Encoder())
        sealed = public.SealedBox(key)
        encrypted = sealed.encrypt(value.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - never include the secret value in errors
        raise ServiceError("رمزنگاری مقدار سکرت ناموفق بود.", code="crypto") from exc
    return base64.b64encode(encrypted).decode("ascii")


def _admin_error_message(raw: bytes) -> str:
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    message = payload.get("message")
    return " ".join(str(message or "").split())[:180]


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

    # --- Admin repository / Actions / Secrets ----------------------------
    @property
    def admin_repo(self) -> str | None:
        repo = (self.config.backup_repository or "").strip()
        if repo and REPO_RE.match(repo) and not repo.startswith(".") and "/.." not in repo:
            return repo
        return None

    def admin_token(self, *, secrets: bool = False) -> str | None:
        if secrets:
            return self.config.github_token or None
        return self.config.github_token or self.config.backup_token or None

    def admin_status(self) -> dict[str, Any]:
        return {
            "repo": self.admin_repo,
            "token": bool(self.admin_token()),
            "secrets_token": bool(self.admin_token(secrets=True)),
        }

    async def _admin_request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        secrets: bool = False,
        max_bytes: int = 2_000_000,
    ) -> Any:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        token = self.admin_token(secrets=secrets)
        if not token:
            raise ServiceError(ADMIN_SECRETS_TOKEN_MISSING if secrets else ADMIN_TOKEN_MISSING)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bale-hub-bot",
            "Authorization": f"Bearer {token}",
        }
        data: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        url = path if path.startswith("https://") else API + path
        try:
            _, status, _, raw = await asyncio.wait_for(
                self.fetcher.fetch_bytes(
                    url, max_bytes=max_bytes, headers=headers, method=method, data=data
                ),
                timeout=20,
            )
        except (FetchError, TimeoutError, OSError) as exc:
            raise ServiceError("ارتباط با گیت‌هاب برقرار نشد. کمی بعد دوباره تلاش کنید.", retryable=True) from exc
        if status >= 400:
            message = _admin_error_message(raw)
            lower = message.lower()
            if status == 403 and "rate limit" in lower:
                raise ServiceError("سقف درخواست‌های گیت‌هاب پر شده است. کمی بعد دوباره تلاش کنید.", retryable=True, code="rate_limit")
            if status in {401, 403}:
                raise ServiceError(
                    "دسترسی توکن مدیریت گیت‌هاب کافی نیست یا توکن نامعتبر است. "
                    "مجوزهای Contents، Actions، Workflows و Secrets را بررسی کنید.",
                    code="unauthorized",
                )
            if status == 404:
                raise ServiceError("مورد درخواستی در گیت‌هاب پیدا نشد.", code="not_found")
            if status == 409:
                raise ServiceError("فایل یا workflow تغییر کرده است. صفحه را تازه کنید و دوباره تلاش کنید.", code="conflict")
            if status == 422:
                detail = f": {message}" if message else "."
                raise ServiceError(f"درخواست گیت‌هاب نامعتبر است{detail}", code="invalid")
            if status == 429 or status >= 500:
                raise ServiceError("سرویس گیت‌هاب موقتاً در دسترس نیست. کمی بعد دوباره تلاش کنید.", retryable=True)
            raise ServiceError(f"سرویس گیت‌هاب خطای {status} برگرداند.")
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise ServiceError("پاسخ گیت‌هاب قابل خواندن نبود.", retryable=True) from exc

    async def admin_repo_info(self) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        data = await self._admin_request("GET", f"/repos/{repo}")
        if not isinstance(data, dict):
            raise ServiceError("اطلاعات مخزن قابل خواندن نبود.")
        permissions = data.get("permissions")
        permissions = permissions if isinstance(permissions, dict) else {}
        return {
            "full_name": str(data.get("full_name") or repo),
            "default_branch": str(data.get("default_branch") or "main"),
            "private": bool(data.get("private")),
            "description": " ".join(str(data.get("description") or "").split())[:200],
            "html_url": str(data.get("html_url") or f"https://github.com/{repo}"),
            "pushed_at": str(data.get("pushed_at") or ""),
            "can_push": bool(permissions.get("push")),
            "can_admin": bool(permissions.get("admin")),
        }

    async def admin_list_dir(self, path: str = "") -> list[dict[str, Any]]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        safe_path = normalize_repo_path(path, allow_empty=True)
        url = f"/repos/{repo}/contents" + (f"/{quote(safe_path, safe='/')}" if safe_path else "")
        data = await self._admin_request("GET", url)
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            raise ServiceError("فهرست پوشه مخزن قابل خواندن نبود.")
        entries: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if not name or "\x00" in name:
                continue
            entries.append(
                {
                    "name": name,
                    "type": str(item.get("type") or "file"),
                    "path": str(item.get("path") or ""),
                    "size": int(item.get("size") or 0),
                    "sha": str(item.get("sha") or ""),
                }
            )
        entries.sort(key=lambda entry: (0 if entry["type"] == "dir" else 1, entry["name"].casefold()))
        return entries[:200]

    async def admin_get_file(self, path: str) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        safe_path = normalize_repo_path(path)
        data = await self._admin_request(
            "GET", f"/repos/{repo}/contents/{quote(safe_path, safe='/')}", max_bytes=2_000_000
        )
        if isinstance(data, list) or (isinstance(data, dict) and data.get("type") == "dir"):
            raise ServiceError("این مسیر یک پوشه است.", code="is_dir")
        if not isinstance(data, dict) or data.get("type") != "file":
            raise ServiceError("فایل موردنظر پیدا نشد.", code="not_found")
        size = int(data.get("size") or 0)
        if size > ADMIN_FILE_MAX_BYTES:
            raise ServiceError("حجم این فایل برای ویرایش متنی زیاد است (حداکثر ۵۱۲ کیلوبایت).", code="too_large")
        if data.get("encoding") != "base64":
            raise ServiceError("محتوای فایل قابل خواندن نبود.", code="binary")
        try:
            raw = base64.b64decode(str(data.get("content") or ""))
        except (ValueError, TypeError) as exc:
            raise ServiceError("محتوای فایل قابل خواندن نبود.", code="binary") from exc
        if len(raw) > ADMIN_FILE_MAX_BYTES:
            raise ServiceError("حجم این فایل برای ویرایش متنی زیاد است (حداکثر ۵۱۲ کیلوبایت).", code="too_large")
        if b"\x00" in raw:
            raise ServiceError("این فایل متنی نیست و از پنل قابل ویرایش نیست.", code="binary")
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ServiceError("این فایل با کدگذاری UTF-8 ذخیره نشده و قابل ویرایش نیست.", code="binary") from exc
        return {
            "path": str(data.get("path") or safe_path),
            "sha": str(data.get("sha") or ""),
            "size": len(raw),
            "content": content,
            "html_url": str(data.get("html_url") or ""),
        }

    async def admin_save_file(
        self,
        path: str,
        content: str,
        *,
        sha: str | None = None,
        message: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        safe_path = normalize_repo_path(path)
        if not isinstance(content, str):
            raise ServiceError("محتوای فایل معتبر نیست.")
        encoded_content = content.encode("utf-8")
        if len(encoded_content) > ADMIN_FILE_MAX_BYTES:
            raise ServiceError("حجم محتوای فایل بیشتر از حد مجاز (۵۱۲ کیلوبایت) است.")
        body: dict[str, Any] = {
            "message": " ".join((message or f"Update {safe_path} via admin panel").split())[:200],
            "content": base64.b64encode(encoded_content).decode("ascii"),
        }
        if sha:
            body["sha"] = sha
        if branch:
            body["branch"] = validate_branch(branch)
        data = await self._admin_request(
            "PUT", f"/repos/{repo}/contents/{quote(safe_path, safe='/')}", body=body, max_bytes=4_000_000
        )
        data = data if isinstance(data, dict) else {}
        commit = data.get("commit") if isinstance(data.get("commit"), dict) else {}
        content_info = data.get("content") if isinstance(data.get("content"), dict) else {}
        return {
            "path": str(content_info.get("path") or safe_path),
            "sha": str(content_info.get("sha") or ""),
            "commit": str(commit.get("sha") or ""),
            "html_url": str(commit.get("html_url") or content_info.get("html_url") or ""),
        }

    async def admin_delete_file(
        self, path: str, sha: str, *, message: str | None = None, branch: str | None = None
    ) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        safe_path = normalize_repo_path(path)
        body: dict[str, Any] = {
            "message": " ".join((message or f"Delete {safe_path} via admin panel").split())[:200],
            "sha": sha,
        }
        if branch:
            body["branch"] = validate_branch(branch)
        data = await self._admin_request(
            "DELETE", f"/repos/{repo}/contents/{quote(safe_path, safe='/')}", body=body, max_bytes=4_000_000
        )
        data = data if isinstance(data, dict) else {}
        commit = data.get("commit") if isinstance(data.get("commit"), dict) else {}
        return {"path": safe_path, "commit": str(commit.get("sha") or ""), "html_url": str(commit.get("html_url") or "")}

    @staticmethod
    def _workflow_item(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": int(item.get("id") or 0),
            "name": " ".join(str(item.get("name") or "without name").split())[:100],
            "path": str(item.get("path") or ""),
            "state": str(item.get("state") or ""),
            "html_url": str(item.get("html_url") or ""),
        }

    async def admin_list_workflows(self) -> list[dict[str, Any]]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        data = await self._admin_request("GET", f"/repos/{repo}/actions/workflows?per_page=100")
        items = data.get("workflows") if isinstance(data, dict) else None
        workflows = []
        for item in items or []:
            if not isinstance(item, dict) or not int(item.get("id") or 0):
                continue
            workflows.append(self._workflow_item(item))
        return workflows

    async def admin_get_workflow(self, workflow_id: int) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        data = await self._admin_request("GET", f"/repos/{repo}/actions/workflows/{int(workflow_id)}")
        if not isinstance(data, dict):
            raise ServiceError("اطلاعات workflow قابل خواندن نبود.")
        return self._workflow_item(data)

    async def admin_workflow_runs(self, workflow_id: int, limit: int = 5) -> list[dict[str, Any]]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        per_page = max(1, min(limit, 20))
        data = await self._admin_request(
            "GET", f"/repos/{repo}/actions/workflows/{int(workflow_id)}/runs?per_page={per_page}"
        )
        items = data.get("workflow_runs") if isinstance(data, dict) else None
        runs: list[dict[str, Any]] = []
        for item in items or []:
            if not isinstance(item, dict) or not int(item.get("id") or 0):
                continue
            actor = item.get("actor") if isinstance(item.get("actor"), dict) else {}
            runs.append(
                {
                    "id": int(item.get("id") or 0),
                    "run_number": int(item.get("run_number") or 0),
                    "status": str(item.get("status") or ""),
                    "conclusion": str(item.get("conclusion") or ""),
                    "branch": str(item.get("head_branch") or ""),
                    "event": str(item.get("event") or ""),
                    "title": " ".join(str(item.get("display_title") or item.get("name") or "").split())[:100],
                    "created_at": str(item.get("created_at") or ""),
                    "html_url": str(item.get("html_url") or ""),
                    "actor": str(actor.get("login") or ""),
                }
            )
        return runs

    async def admin_workflow_dispatch(self, workflow_id: int, ref: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        ref_value = validate_branch(ref)
        body: dict[str, Any] = {"ref": ref_value}
        if inputs:
            if not isinstance(inputs, dict):
                raise ServiceError("ورودی‌های workflow باید به شکل JSON object باشند.")
            body["inputs"] = inputs
        await self._admin_request(
            "POST",
            f"/repos/{repo}/actions/workflows/{int(workflow_id)}/dispatches",
            body=body,
            max_bytes=100_000,
        )
        return {"ref": ref_value}

    async def admin_workflow_toggle(self, workflow_id: int, *, enable: bool) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        action = "enable" if enable else "disable"
        await self._admin_request(
            "PUT", f"/repos/{repo}/actions/workflows/{int(workflow_id)}/{action}", max_bytes=100_000
        )
        return {"enabled": enable}

    async def admin_cancel_run(self, run_id: int) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        await self._admin_request(
            "POST", f"/repos/{repo}/actions/runs/{int(run_id)}/cancel", max_bytes=100_000
        )
        return {"run_id": int(run_id)}

    async def admin_list_secrets(self) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        data = await self._admin_request("GET", f"/repos/{repo}/actions/secrets?per_page=100", secrets=True)
        items = data.get("secrets") if isinstance(data, dict) else None
        secrets_list: list[dict[str, Any]] = []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if not name:
                continue
            secrets_list.append({"name": name, "updated_at": str(item.get("updated_at") or "")})
        secrets_list.sort(key=lambda item: item["name"].casefold())
        total = int(data.get("total_count") or len(secrets_list)) if isinstance(data, dict) else len(secrets_list)
        return {"total_count": total, "secrets": secrets_list}

    async def admin_set_secret(self, name: str, value: str) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        secret_name = validate_secret_name(name)
        if not isinstance(value, str) or value == "":
            raise ServiceError("مقدار سکرت نمی‌تواند خالی باشد.")
        if len(value.encode("utf-8")) > ADMIN_SECRET_MAX_BYTES:
            raise ServiceError("حجم مقدار سکرت بیشتر از حد مجاز (۴۸ کیلوبایت) است.")
        public_data = await self._admin_request("GET", f"/repos/{repo}/actions/secrets/public-key", secrets=True)
        if not isinstance(public_data, dict):
            raise ServiceError("کلید عمومی رمزنگاری سکرت‌ها دریافت نشد.", retryable=True)
        key_id = str(public_data.get("key_id") or "")
        public_key = str(public_data.get("key") or "")
        if not key_id or not public_key:
            raise ServiceError("کلید عمومی رمزنگاری سکرت‌ها دریافت نشد.", retryable=True)
        encrypted_value = encrypt_secret_value(public_key, value)
        await self._admin_request(
            "PUT",
            f"/repos/{repo}/actions/secrets/{quote(secret_name, safe='')}",
            body={"encrypted_value": encrypted_value, "key_id": key_id},
            secrets=True,
            max_bytes=100_000,
        )
        return {"name": secret_name}

    async def admin_delete_secret(self, name: str) -> dict[str, Any]:
        repo = self.admin_repo
        if not repo:
            raise ServiceError("مخزن مدیریتی گیت‌هاب پیکربندی نشده است. STATE_BACKUP_REPOSITORY را تنظیم کنید.")
        secret_name = validate_secret_name(name)
        await self._admin_request(
            "DELETE",
            f"/repos/{repo}/actions/secrets/{quote(secret_name, safe='')}",
            secrets=True,
            max_bytes=100_000,
        )
        return {"name": secret_name}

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
