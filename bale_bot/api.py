from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

import aiohttp

DEFAULT_BASE = "https://tapi.bale.ai"


class BaleError(Exception):
    def __init__(
        self,
        code: int | None,
        description: str,
        *,
        retry_after: float | None = None,
        status: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(f"BaleError({code}): {description}")
        self.code = code
        self.description = description
        self.retry_after = retry_after
        self.status = status
        if retryable is None:
            retryable = code in {429, 500, 502, 503, 504} or code is None
        self.retryable = retryable


def sanitize_upload_name(name: str, fallback: str = "file.bin") -> str:
    raw = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    raw = raw.strip().replace(" ", "_")
    suffix = ""
    part_match = re.match(r"^(.+?)((?:\.(?:zip|7z|rar|tar|gz|bz2|xz))?\.\d{3})$", raw, re.IGNORECASE)
    if part_match:
        raw = part_match.group(1)
        suffix = part_match.group(2).lower()
    elif "." in raw:
        base, ext = raw.rsplit(".", 1)
        if re.fullmatch(r"[A-Za-z0-9]{1,8}", ext):
            suffix = "." + ext.lower()
            raw = base
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("._-")
    if not ascii_part:
        import hashlib

        ascii_part = "file_" + hashlib.sha1(str(name or fallback).encode("utf-8")).hexdigest()[:8]
    return (ascii_part[:72] + suffix) or fallback


class BaleAPI:
    def __init__(
        self,
        token: str,
        *,
        base_url: str | None = None,
        session: aiohttp.ClientSession | None = None,
        timeout: float = 35,
    ) -> None:
        self.token = token
        self.base_url = (base_url or os.environ.get("BALE_API_BASE") or DEFAULT_BASE).rstrip("/")
        self._external_session = session
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout, sock_connect=15, sock_read=timeout)

    def _url(self, method: str) -> str:
        return f"{self.base_url}/bot{self.token}/{method}"

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
            self._external_session = None
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed and self._external_session is None:
            await self._session.close()
        self._session = None

    async def _request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        timeout: float | None = None,
        max_attempts: int = 3,
    ) -> Any:
        session = await self._ensure_session()
        url = self._url(method)
        payload = params or {}
        last_error: BaleError | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                if files:
                    form = aiohttp.FormData()
                    for key, value in payload.items():
                        if value is None:
                            continue
                        if isinstance(value, bool):
                            form.add_field(key, "true" if value else "false")
                        elif isinstance(value, (dict, list)):
                            form.add_field(key, json.dumps(value, ensure_ascii=False, separators=(",", ":")))
                        else:
                            form.add_field(key, str(value))
                    for field, (filename, content, content_type) in files.items():
                        form.add_field(field, content, filename=filename, content_type=content_type)
                    request_ctx = session.post(url, data=form, timeout=aiohttp.ClientTimeout(total=timeout or 180))
                else:
                    request_ctx = session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=timeout or self._timeout.total))
                async with request_ctx as response:
                    status = response.status
                    text = await response.text(errors="replace")
            except TimeoutError as exc:
                last_error = BaleError(None, "مهلت ارتباط با بله تمام شد.", retryable=True)
                if attempt < max_attempts:
                    await asyncio.sleep(min(5, attempt * 1.5))
                    continue
                raise last_error from exc
            except aiohttp.ClientError as exc:
                last_error = BaleError(None, "ارتباط با سرور بله برقرار نشد.", retryable=True)
                if attempt < max_attempts:
                    await asyncio.sleep(min(5, attempt * 1.5))
                    continue
                raise last_error from exc
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            if status == 200 and isinstance(data, dict) and data.get("ok"):
                return data.get("result")
            code: int | None = None
            description = ""
            retry_after: float | None = None
            if isinstance(data, dict):
                code = data.get("error_code") if isinstance(data.get("error_code"), int) else data.get("code")
                description = str(data.get("description") or data.get("message") or "")
                parameters = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
                if parameters.get("retry_after") is not None:
                    try:
                        retry_after = float(parameters["retry_after"])
                    except (TypeError, ValueError):
                        retry_after = None
            if not description:
                description = text[:300] if text else f"HTTP {status}"
            error = BaleError(code if code is not None else status, description, retry_after=retry_after, status=status)
            if (status == 429 or status >= 500) and attempt < max_attempts:
                last_error = error
                delay = retry_after if retry_after is not None else attempt * 1.5
                await asyncio.sleep(min(30, max(0.5, delay)))
                continue
            raise error
        assert last_error is not None
        raise last_error

    # --- Core methods ----------------------------------------------------
    async def call(self, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        return await self._request(method, params, **kwargs)

    async def get_me(self) -> dict[str, Any]:
        return await self._request("getMe", max_attempts=5)

    async def get_updates(
        self, *, offset: int | None = None, timeout: int = 25, limit: int = 50
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"timeout": timeout, "limit": limit}
        if offset is not None:
            params["offset"] = offset
        result = await self._request("getUpdates", params, timeout=timeout + 15, max_attempts=2)
        return result if isinstance(result, list) else []

    async def set_my_commands(self, commands: list[dict[str, str]]) -> Any:
        return await self._request("setMyCommands", {"commands": commands})

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = "HTML",
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_markup:
            params["reply_markup"] = reply_markup
        return await self._request("sendMessage", params)

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = "HTML",
    ) -> Any:
        params: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_markup is not None:
            params["reply_markup"] = reply_markup
        return await self._request("editMessageText", params)

    async def delete_message(self, chat_id: int, message_id: int) -> Any:
        return await self._request("deleteMessage", {"chat_id": chat_id, "message_id": message_id})

    async def answer_callback_query(
        self, callback_query_id: str, *, text: str | None = None, show_alert: bool = False
    ) -> Any:
        params: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            params["text"] = text[:190]
            params["show_alert"] = show_alert
        return await self._request("answerCallbackQuery", params)

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> Any:
        return await self._request("sendChatAction", {"chat_id": chat_id, "action": action})

    async def _send_file(
        self,
        method: str,
        field: str,
        chat_id: int,
        content: bytes,
        filename: str,
        *,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = "HTML",
        content_type: str = "application/octet-stream",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"chat_id": chat_id}
        if caption:
            params["caption"] = caption[:1024]
            if parse_mode:
                params["parse_mode"] = parse_mode
        if reply_markup:
            params["reply_markup"] = reply_markup
        if extra:
            params.update(extra)
        safe_name = sanitize_upload_name(filename)
        return await self._request(
            method,
            params,
            files={field: (safe_name, content, content_type)},
            timeout=180,
            max_attempts=2,
        )

    async def send_photo(
        self,
        chat_id: int,
        photo: bytes,
        filename: str = "photo.jpg",
        *,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        content_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        return await self._send_file(
            "sendPhoto", "photo", chat_id, photo, filename, caption=caption,
            reply_markup=reply_markup, content_type=content_type,
        )

    async def send_video(
        self,
        chat_id: int,
        video: bytes,
        filename: str = "video.mp4",
        *,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        content_type: str = "video/mp4",
        duration: int | None = None,
    ) -> dict[str, Any]:
        extra = {"duration": duration} if duration else None
        return await self._send_file(
            "sendVideo", "video", chat_id, video, filename, caption=caption,
            reply_markup=reply_markup, content_type=content_type, extra=extra,
        )

    async def send_audio(
        self,
        chat_id: int,
        audio: bytes,
        filename: str = "audio.m4a",
        *,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        content_type: str = "audio/mp4",
    ) -> dict[str, Any]:
        return await self._send_file(
            "sendAudio", "audio", chat_id, audio, filename, caption=caption,
            reply_markup=reply_markup, content_type=content_type,
        )

    async def send_document(
        self,
        chat_id: int,
        document: bytes,
        filename: str = "file.bin",
        *,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        return await self._send_file(
            "sendDocument", "document", chat_id, document, filename, caption=caption,
            reply_markup=reply_markup, content_type=content_type,
        )

    async def send_cached_photo(
        self,
        chat_id: int,
        file_id: str,
        *,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = "HTML",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"chat_id": chat_id, "photo": file_id}
        if caption:
            params["caption"] = caption[:1024]
            if parse_mode:
                params["parse_mode"] = parse_mode
        if reply_markup:
            params["reply_markup"] = reply_markup
        return await self._request("sendPhoto", params)

    async def send_cached_video(
        self,
        chat_id: int,
        file_id: str,
        *,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str | None = "HTML",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"chat_id": chat_id, "video": file_id}
        if caption:
            params["caption"] = caption[:1024]
            if parse_mode:
                params["parse_mode"] = parse_mode
        if reply_markup:
            params["reply_markup"] = reply_markup
        return await self._request("sendVideo", params)

    async def send_invoice(
        self,
        chat_id: int,
        *,
        title: str,
        description: str,
        payload: str,
        provider_token: str,
        currency: str,
        prices: list[dict[str, Any]],
        photo_url: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "title": title[:255],
            "description": description[:500],
            "payload": payload,
            "provider_token": provider_token,
            "currency": currency,
            "prices": prices,
        }
        if photo_url:
            params["photo_url"] = photo_url
        return await self._request("sendInvoice", params, timeout=60)

    async def answer_pre_checkout_query(
        self, pre_checkout_query_id: str, ok: bool, error_message: str | None = None
    ) -> Any:
        params: dict[str, Any] = {"pre_checkout_query_id": pre_checkout_query_id, "ok": ok}
        if error_message:
            params["error_message"] = error_message[:200]
        return await self._request("answerPreCheckoutQuery", params, timeout=8, max_attempts=1)

    async def inquire_transaction(self, transaction_id: str) -> Any:
        return await self._request("inquireTransaction", {"transaction_id": transaction_id}, timeout=20)

    async def get_file(self, file_id: str) -> dict[str, Any]:
        return await self._request("getFile", {"file_id": file_id})

    async def download_file(self, file_id: str, dest: Path, *, max_bytes: int) -> Path:
        info = await self.get_file(file_id)
        file_path = str(info.get("file_path") or "")
        if not file_path or ".." in file_path or file_path.startswith("/"):
            raise BaleError(None, "invalid file path", retryable=False)
        base = self.base_url.replace("https://tapi.", "https://", 1)
        url = f"{self.base_url}/file/bot{self.token}/{file_path}"
        session = await self._ensure_session()
        dest.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=180)) as response:
            if response.status != 200:
                raise BaleError(response.status, f"file download failed on {base}", retryable=response.status >= 500)
            size = response.headers.get("Content-Length")
            if size and size.isdigit() and int(size) > max_bytes:
                raise BaleError(None, "file too large", retryable=False)
            with dest.open("wb") as handle:
                async for chunk in response.content.iter_chunked(131072):
                    total += len(chunk)
                    if total > max_bytes:
                        raise BaleError(None, "file too large", retryable=False)
                    handle.write(chunk)
        return dest
