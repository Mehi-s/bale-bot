from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
MAX_REDIRECTS = 5
ALLOWED_PORTS = {80, 443}


class FetchError(Exception):
    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.retryable = retryable


class UnsafeURLError(FetchError):
    pass


class TooLargeError(FetchError):
    pass


def is_public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global and not ip.is_multicast)


def _parse_url(url: str) -> tuple[str, str, int]:
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise UnsafeURLError("نشانی واردشده معتبر نیست.") from exc
    if parts.scheme.lower() not in {"http", "https"}:
        raise UnsafeURLError("فقط نشانی‌های http و https پشتیبانی می‌شوند.")
    if parts.username or parts.password:
        raise UnsafeURLError("نشانی حاوی نام کاربری یا رمز عبور پذیرفته نیست.")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host or len(host) > 253:
        raise UnsafeURLError("دامنه نشانی معتبر نیست.")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
        raise UnsafeURLError("دسترسی به نشانی‌های داخلی مجاز نیست.")
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise UnsafeURLError("پورت نشانی معتبر نیست.") from exc
    if port not in ALLOWED_PORTS:
        raise UnsafeURLError("پورت نشانی مجاز نیست (فقط 80 و 443).")
    return parts.scheme.lower(), host, port


async def resolve_public(host: str, port: int) -> list[str]:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        literal = False
    else:
        literal = True
    if literal:
        if not is_public_ip(host):
            raise UnsafeURLError("دسترسی به نشانی‌های داخلی یا خصوصی مجاز نیست.")
        return [host]
    loop = asyncio.get_running_loop()
    system_ips: set[str] = set()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        system_ips = {info[4][0] for info in infos}
    except OSError:
        system_ips = set()
    if system_ips and all(is_public_ip(ip) for ip in system_ips):
        return sorted(system_ips)
    doh_ips = await _resolve_doh(host)
    if doh_ips and all(is_public_ip(ip) for ip in doh_ips):
        return sorted(doh_ips)
    if system_ips or doh_ips:
        raise UnsafeURLError("دامنه به نشانی داخلی یا خصوصی اشاره می‌کند و مسدود شد.")
    raise FetchError("نام دامنه پیدا نشد. اتصال شبکه یا دامنه را بررسی کنید.", retryable=True)


async def _resolve_doh(host: str) -> set[str]:
    results: set[str] = set()
    timeout = aiohttp.ClientTimeout(total=6)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for kind in ("A", "AAAA"):
                try:
                    async with session.get(
                        "https://cloudflare-dns.com/dns-query",
                        params={"name": host, "type": kind},
                        headers={"accept": "application/dns-json"},
                    ) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.json(content_type=None)
                except (TimeoutError, aiohttp.ClientError, ValueError):
                    continue
                for answer in data.get("Answer") or []:
                    if answer.get("type") in (1, 28):
                        value = str(answer.get("data") or "")
                        try:
                            results.add(str(ipaddress.ip_address(value)))
                        except ValueError:
                            continue
    except Exception:  # pragma: no cover - network dependent
        return set()
    return results


class PinnedResolver(AbstractResolver):
    def __init__(self) -> None:
        self.pinned: dict[str, list[str]] = {}

    async def resolve(
        self, host: str, port: int = 0, family: int = socket.AF_INET
    ) -> list[ResolveResult]:
        addresses = self.pinned.get(host.lower())
        if not addresses:
            addresses = await resolve_public(host.lower(), port or 443)
        results: list[ResolveResult] = []
        for address in addresses:
            ip = ipaddress.ip_address(address)
            fam = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
            if family not in (socket.AF_UNSPEC, fam, 0):
                continue
            results.append(
                ResolveResult(
                    hostname=host,
                    host=address,
                    port=port,
                    family=fam,
                    proto=socket.IPPROTO_TCP,
                    flags=socket.AI_NUMERICHOST,
                )
            )
        if not results:
            raise OSError(f"no public address for {host}")
        return results

    async def close(self) -> None:
        self.pinned.clear()


@dataclass(slots=True)
class DownloadResult:
    url: str
    path: Path
    filename: str
    content_type: str
    size: int


class SafeFetcher:
    """HTTP client that refuses private/loopback targets and pins DNS answers."""

    def __init__(self, *, timeout: float = 20, user_agent: str = USER_AGENT) -> None:
        self._timeout = aiohttp.ClientTimeout(total=timeout, sock_connect=10, sock_read=timeout)
        self._user_agent = user_agent
        self._resolver = PinnedResolver()
        self._session: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> SafeFetcher:
        await self._ensure_session()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(
                resolver=self._resolver, ttl_dns_cache=0, limit=40, enable_cleanup_closed=True
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=self._timeout,
                headers={"User-Agent": self._user_agent},
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=True,
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _pin(self, url: str) -> tuple[str, str, int]:
        scheme, host, port = _parse_url(url)
        addresses = await resolve_public(host, port)
        self._resolver.pinned[host] = addresses
        return scheme, host, port

    async def _open(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        data: Any = None,
        max_redirects: int = MAX_REDIRECTS,
    ) -> tuple[aiohttp.ClientResponse, aiohttp.ClientSession]:
        session = await self._ensure_session()
        current = url.strip()
        for _ in range(max_redirects + 1):
            await self._pin(current)
            try:
                response = await session.request(
                    method, current, headers=headers, params=params, data=data, allow_redirects=False
                )
            except TimeoutError as exc:
                raise FetchError("مهلت اتصال به مقصد به پایان رسید.", retryable=True) from exc
            except aiohttp.ClientError as exc:
                raise FetchError("اتصال به مقصد برقرار نشد.", retryable=True) from exc
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                response.release()
                if not location:
                    raise FetchError("پاسخ تغییرمسیر مقصد معتبر نبود.", status=response.status)
                current = urljoin(current, location)
                if response.status == 303 or (response.status in {301, 302} and method == "POST"):
                    method = "GET"
                    data = None
                params = None
                continue
            return response, session
        raise FetchError("تعداد تغییرمسیرهای مقصد بیش از حد مجاز است.")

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
        response, _ = await self._open(method, url, headers=headers, params=params, data=data)
        try:
            final_url = str(response.url)
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise TooLargeError("حجم پاسخ مقصد بیش از حد مجاز است.", status=response.status)
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.content.iter_chunked(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise TooLargeError("حجم پاسخ مقصد بیش از حد مجاز است.", status=response.status)
                chunks.append(chunk)
            return final_url, response.status, dict(response.headers), b"".join(chunks)
        except TimeoutError as exc:
            raise FetchError("دریافت پاسخ مقصد بیش از حد طول کشید.", retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise FetchError("ارتباط هنگام دریافت داده قطع شد.", retryable=True) from exc
        finally:
            response.release()

    async def fetch_json(
        self,
        url: str,
        *,
        max_bytes: int = 3_000_000,
        headers: dict[str, str] | None = None,
    ) -> Any:
        merged = {"Accept": "application/json"}
        if headers:
            merged.update(headers)
        _, status, _, body = await self.fetch_bytes(url, max_bytes=max_bytes, headers=merged)
        if status >= 400:
            raise FetchError(f"سرویس مقصد خطای {status} برگرداند.", status=status, retryable=status >= 500 or status == 429)
        try:
            return json.loads(body.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise FetchError("پاسخ سرویس مقصد قابل خواندن نبود.") from exc

    async def _open_pinned(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        method: str = "GET",
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> tuple[aiohttp.ClientResponse, str]:
        session = await self._ensure_session()
        current = url.strip()
        for _ in range(MAX_REDIRECTS + 1):
            await self._pin(current)
            try:
                request_kwargs: dict[str, Any] = {"headers": headers, "allow_redirects": False}
                if timeout is not None:
                    request_kwargs["timeout"] = timeout
                response = await session.request(method, current, **request_kwargs)
            except TimeoutError as exc:
                raise FetchError("مهلت اتصال به مقصد به پایان رسید.", retryable=True) from exc
            except aiohttp.ClientError as exc:
                raise FetchError("اتصال به مقصد برقرار نشد.", retryable=True) from exc
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                response.release()
                if not location:
                    raise FetchError("پاسخ تغییرمسیر مقصد معتبر نبود.", status=response.status)
                current = urljoin(current, location)
                method = "GET"
                continue
            return response, current
        raise FetchError("تعداد تغییرمسیرهای مقصد بیش از حد مجاز است.")

    async def download_to(
        self,
        url: str,
        dest: Path,
        *,
        max_bytes: int,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> DownloadResult:
        client_timeout = (
            aiohttp.ClientTimeout(total=timeout, sock_connect=15, sock_read=60) if timeout is not None else None
        )
        response, final_url = await self._open_pinned(url, headers=headers, timeout=client_timeout)
        try:
            if response.status >= 400:
                status = response.status
                raise FetchError(
                    f"سرور مقصد خطای {status} برگرداند.",
                    status=status,
                    retryable=status >= 500 or status == 429,
                )
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise TooLargeError("حجم فایل بیشتر از سقف مجاز دانلود است.", status=response.status)
            dest.parent.mkdir(parents=True, exist_ok=True)
            total = 0
            with dest.open("wb") as handle:
                async for chunk in response.content.iter_chunked(131072):
                    total += len(chunk)
                    if total > max_bytes:
                        raise TooLargeError("حجم فایل بیشتر از سقف مجاز دانلود است.")
                    handle.write(chunk)
            name = _filename_from_headers(response.headers, final_url)
            return DownloadResult(
                url=final_url,
                path=dest,
                filename=name,
                content_type=response.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip(),
                size=total,
            )
        except TimeoutError as exc:
            if dest.exists():
                dest.unlink(missing_ok=True)
            raise FetchError("دریافت فایل بیش از حد طول کشید.", retryable=True) from exc
        except aiohttp.ClientError as exc:
            if dest.exists():
                dest.unlink(missing_ok=True)
            raise FetchError("ارتباط هنگام دریافت فایل قطع شد.", retryable=True) from exc
        except BaseException:
            if dest.exists():
                dest.unlink(missing_ok=True)
            raise
        finally:
            response.release()


def _filename_from_headers(headers: Any, url: str) -> str:
    from urllib.parse import unquote

    disposition = headers.get("Content-Disposition", "") if headers else ""
    for part in disposition.split(";")[1:]:
        part = part.strip()
        if part.lower().startswith("filename*="):
            value = part.split("=", 1)[1].strip().strip('"')
            if "''" in value:
                value = value.split("''", 1)[1]
            return unquote(value)
    for part in disposition.split(";")[1:]:
        part = part.strip()
        if part.lower().startswith("filename="):
            return unquote(part.split("=", 1)[1].strip().strip('"'))
    path = urlsplit(url).path
    name = unquote(path.rsplit("/", 1)[-1]) if path else ""
    return name or "download"
