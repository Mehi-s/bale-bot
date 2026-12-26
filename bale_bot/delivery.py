from __future__ import annotations

import shutil
import zipfile
from pathlib import Path
from typing import Any

from .api import BaleAPI, BaleError, sanitize_upload_name
from .config import Config
from .util import chunk_text, esc, format_bytes


class DeliveryError(Exception):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.retryable = retryable


class Delivery:
    def __init__(self, api: BaleAPI, config: Config) -> None:
        self.api = api
        self.config = config

    def _wrap(self, exc: BaleError) -> DeliveryError:
        retryable = bool(exc.retryable)
        text = "ارسال پیام در بله ناموفق بود."
        if exc.code == 403:
            text = "ربات اجازه ارسال پیام به این گفتگو را ندارد (شاید کاربر ربات را بلاک کرده است)."
            retryable = False
        return DeliveryError(text, retryable=retryable)

    async def send_text(
        self,
        chat_id: int,
        text: str,
        keyboard: dict[str, Any] | None = None,
        *,
        plain_fallback: bool = True,
    ) -> list[dict[str, Any]]:
        parts = chunk_text(text, 3500) or ["…"]
        sent: list[dict[str, Any]] = []
        for index, part in enumerate(parts):
            markup = keyboard if index == len(parts) - 1 else None
            try:
                sent.append(await self.api.send_message(chat_id, part, reply_markup=markup, parse_mode="HTML"))
            except BaleError as exc:
                desc = (exc.description or "").lower()
                if plain_fallback and exc.code == 400 and ("entit" in desc or "parse" in desc or "html" in desc):
                    import html as html_lib
                    import re

                    plain = html_lib.unescape(re.sub(r"<[^>]+>", "", part))
                    try:
                        sent.append(await self.api.send_message(chat_id, plain, reply_markup=markup, parse_mode=None))
                        continue
                    except BaleError as exc2:
                        exc = exc2
                raise self._wrap(exc) from exc
        return sent

    async def send_photo(
        self,
        chat_id: int,
        photo: bytes,
        filename: str,
        caption: str,
        keyboard: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if len(photo) > self.config.photo_limit:
            return await self.send_document(chat_id, photo, filename, caption, keyboard)
        try:
            return await self.api.send_photo(chat_id, photo, filename, caption=caption, reply_markup=keyboard)
        except BaleError as exc:
            raise self._wrap(exc) from exc

    async def send_document(
        self,
        chat_id: int,
        document: bytes,
        filename: str,
        caption: str | None = None,
        keyboard: dict[str, Any] | None = None,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        if len(document) > self.config.upload_limit:
            raise DeliveryError("حجم فایل برای ارسال در بله بیش از حد مجاز است.")
        try:
            return await self.api.send_document(
                chat_id, document, sanitize_upload_name(filename), caption=caption,
                reply_markup=keyboard, content_type=content_type,
            )
        except BaleError as exc:
            raise self._wrap(exc) from exc

    async def send_file_smart(
        self,
        chat_id: int,
        path: Path,
        filename: str,
        *,
        title: str = "",
        kind: str = "document",
        caption: str | None = None,
        keyboard: dict[str, Any] | None = None,
        extra_caption: str | None = None,
    ) -> list[dict[str, Any]]:
        """Deliver a local file as a Bale file; compress/split when above upload cap."""
        if not path.is_file():
            raise DeliveryError("فایل خروجی پیدا نشد.")
        size = path.stat().st_size
        limit = self.config.upload_limit
        prefix = f"{esc(title, 70)}\n" if title else ""
        if caption is None:
            caption = f"{prefix}📦 حجم: {format_bytes(size)}"
            if extra_caption:
                caption += f"\n{extra_caption}"
        sent: list[dict[str, Any]] = []
        if size <= limit:
            data = path.read_bytes()
            safe_name = sanitize_upload_name(filename)
            try:
                if kind == "video" and path.suffix.lower() in {".mp4", ".mkv", ".mov", ".webm"}:
                    sent.append(await self.api.send_video(chat_id, data, safe_name, caption=caption, reply_markup=keyboard))
                elif kind == "audio" and path.suffix.lower() in {".m4a", ".mp3", ".ogg", ".opus", ".wav"}:
                    ctype = "audio/mp4" if path.suffix.lower() == ".m4a" else "audio/mpeg"
                    sent.append(await self.api.send_audio(chat_id, data, safe_name, caption=caption, reply_markup=keyboard, content_type=ctype))
                else:
                    sent.append(
                        await self.api.send_document(
                            chat_id, data, safe_name, caption=caption, reply_markup=keyboard,
                            content_type="application/zip" if path.suffix.lower() == ".zip" else "application/octet-stream",
                        )
                    )
            except BaleError as exc:
                raise self._wrap(exc) from exc
            return sent

        # Too big: make a genuine deflated ZIP and split if still needed.
        if path.suffix.lower() == ".zip":
            zip_path = path
            archive_name = self._archive_name(filename, path.name)
        else:
            zip_path = path.with_name(path.name + ".zip")
            archive_name = self._archive_name(filename, path.name)
            self._make_zip(path, zip_path, filename or path.name)
        zip_size = zip_path.stat().st_size
        if zip_size <= limit:
            data = zip_path.read_bytes()
            try:
                sent.append(
                    await self.api.send_document(
                        chat_id, data, sanitize_upload_name(archive_name), caption=caption + "\n🗜 در قالب ZIP فشرده شد.",
                        reply_markup=keyboard, content_type="application/zip",
                    )
                )
            except BaleError as exc:
                raise self._wrap(exc) from exc
            finally:
                if zip_path != path:
                    zip_path.unlink(missing_ok=True)
            return sent

        parts = self._split_file(zip_path, limit)
        base_name = sanitize_upload_name(archive_name)
        total = len(parts)
        try:
            for index, part in enumerate(parts, start=1):
                data = part.read_bytes()
                note = (
                    f"{prefix}📦 بخش {index} از {total} — حجم: {format_bytes(len(data))}\n"
                    "همه بخش‌ها را در یک پوشه دانلود کنید، سپس بخش 001 را با 7-Zip باز کنید."
                )
                markup = keyboard if index == total else None
                try:
                    sent.append(
                        await self.api.send_document(
                            chat_id, data, f"{base_name}.{index:03d}", caption=note,
                            reply_markup=markup, content_type="application/octet-stream",
                        )
                    )
                except BaleError as exc:
                    raise self._wrap(exc) from exc
        finally:
            for part in parts:
                part.unlink(missing_ok=True)
            if zip_path != path:
                zip_path.unlink(missing_ok=True)
        return sent

    @staticmethod
    def _archive_name(filename: str, source_name: str) -> str:
        raw = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
        if raw.lower().endswith(".zip"):
            return raw
        name = raw or source_name
        stem = Path(name).stem if "." in name else name
        return f"{stem or 'file'}.zip"

    @staticmethod
    def _make_zip(source: Path, dest: Path, arcname: str, compresslevel: int = 6) -> None:
        clean = arcname.replace("\\", "/").strip("/")
        inner_name = clean.rsplit("/", 1)[-1] or source.name
        if inner_name in {".", ".."}:
            inner_name = source.name
        folder = Path(inner_name).stem.strip(" .") or "file"
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=compresslevel) as archive:
            archive.write(source, arcname=f"{folder}/{inner_name}")

    @staticmethod
    def _split_file(source: Path, chunk_size: int, work_dir: Path | None = None) -> list[Path]:
        folder = work_dir or source.parent
        folder.mkdir(parents=True, exist_ok=True)
        parts: list[Path] = []
        index = 1
        with source.open("rb") as reader:
            while True:
                chunk = reader.read(chunk_size)
                if not chunk:
                    break
                part = folder / f"{source.name}.{index:03d}.part"
                part.write_bytes(chunk)
                parts.append(part)
                index += 1
        return parts


def zip_directory(source_dir: Path, dest_zip: Path, arc_prefix: str = "") -> Path:
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(source_dir.rglob("*")):
            if path.is_file() and not path.name.endswith(".part"):
                archive.write(path, arcname=f"{arc_prefix}/{path.relative_to(source_dir).as_posix()}".lstrip("/"))
    return dest_zip


def safe_rmtree(path: Path, root: Path) -> None:
    try:
        resolved = path.resolve()
        root_resolved = root.resolve()
    except OSError:
        return
    if root_resolved in resolved.parents and resolved.exists():
        shutil.rmtree(resolved, ignore_errors=True)
