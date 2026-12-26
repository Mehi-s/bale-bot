from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .cache import TTLCache
from .config import Config
from .delivery import Delivery, DeliveryError, safe_rmtree
from .grid import PAGE_SIZE as GRID_PAGE_SIZE
from .grid import build_channel_grid, build_video_grid
from .http import FetchError, SafeFetcher
from .quota import QuotaError, QuotaService
from .services.errors import ServiceError
from .services.github import GithubService
from .services.reader import ReaderService
from .services.search import SearchService
from .services.telegram_web import TelegramWebService
from .services.youtube import YoutubeService
from .storage import DEFAULT_MAX_DOWNLOAD_BYTES, Database
from .util import esc, esc_multiline, format_bytes, format_duration, format_tehran, safe_url

log = logging.getLogger("bale_bot.jobs")
ALLOWED_QUALITY_FALLBACK = [240, 360, 480, 720]
IMAGE_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


def ikb(rows: list[list[dict[str, Any] | None]]) -> dict[str, Any]:
    cleaned = [[button for button in row if button] for row in rows]
    return {"inline_keyboard": [row for row in cleaned if row]}


def url_button(text: str, url: str | None) -> dict[str, Any] | None:
    safe = safe_url(url)
    if not safe:
        return None
    return {"text": " ".join(text.split())[:60] or "باز کردن", "url": safe}


class JobManager:
    def __init__(
        self,
        db: Database,
        config: Config,
        quota: QuotaService,
        fetcher: SafeFetcher,
        delivery: Delivery,
        *,
        cache: TTLCache | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.quota = quota
        self.fetcher = fetcher
        self.delivery = delivery
        self.cache = cache or TTLCache(max_items=1024)
        self.youtube = YoutubeService(config, self.cache, fetcher)
        self.search = SearchService(config, self.cache, fetcher)
        self.github = GithubService(config, self.cache, fetcher)
        self.reader = ReaderService(self.cache, fetcher)
        self.telegram = TelegramWebService(self.cache, fetcher)
        self._stopping = False
        self._workers: list[asyncio.Task[None]] = []
        self._condition = asyncio.Condition()
        self._wake = asyncio.Event()

    # --- Lifecycle -------------------------------------------------------
    async def start(self) -> None:
        self._stopping = False
        await self._recover()
        metadata_workers = max(1, min(8, await self.db.get_int("metadata_workers", 2)))
        download_workers = max(1, min(8, await self.db.get_int("download_workers", 2)))
        for index in range(metadata_workers):
            self._workers.append(asyncio.create_task(self._worker_loop("metadata", index), name=f"meta-{index}"))
        for index in range(download_workers):
            self._workers.append(asyncio.create_task(self._worker_loop("download", index), name=f"dl-{index}"))

    def notify(self) -> None:
        self._wake.set()

    async def stop(self, grace: float = 20.0) -> None:
        self._stopping = True
        self._wake.set()
        if not self._workers:
            return
        done, pending = await asyncio.wait(self._workers, timeout=grace)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._workers.clear()

    async def _recover(self) -> None:
        notices: list[tuple[int, str]] = []
        failed_ids: set[str] = set()
        async with self.db.tx() as conn:
            cursor = await conn.execute("SELECT * FROM jobs WHERE status='running'")
            running = [dict(row) for row in await cursor.fetchall()]
            await cursor.close()
            for job in running:
                if int(job["attempts"]) >= int(job["max_attempts"]):
                    await conn.execute(
                        "UPDATE jobs SET status='failed', phase='failed', finished_at=?, error=? WHERE id=?",
                        (time.time(), "interrupted by restart", job["id"]),
                    )
                    failed_ids.add(str(job["id"]))
                    notices.append((int(job["chat_id"]), "اجرای درخواست به دلیل راه‌اندازی مجدد سرور قطع شد. لطفاً دوباره تلاش کنید."))
                else:
                    await conn.execute(
                        "UPDATE jobs SET status='queued', phase='queued', started_at=NULL WHERE id=?",
                        (job["id"],),
                    )
            cursor = await conn.execute(
                "SELECT id, user_id, search_reserved, quota_state FROM jobs "
                "WHERE status='queued' AND cancel_requested=1"
            )
            cancel_requested = [dict(row) for row in await cursor.fetchall()]

            await cursor.close()
            for row in cancel_requested:
                await conn.execute(
                    "UPDATE jobs SET status='cancelled', phase='cancelled', finished_at=? WHERE id=?",
                    (time.time(), row["id"]),
                )
        for job in running:
            await self.quota.release_download(user_id=int(job["user_id"]), job_id=str(job["id"]))
            if str(job["id"]) in failed_ids:
                await self.quota.refund_search(user_id=int(job["user_id"]), job_id=str(job["id"]))
        for row in cancel_requested:
            await self._release_cancelled(row)
        for chat_id, text in notices:
            try:
                await self.delivery.send_text(chat_id, f"❌ {esc(text)}")
            except DeliveryError:
                pass

    async def _release_cancelled(self, row: dict[str, Any]) -> None:
        job_id = str(row["id"])
        user_id = int(row["user_id"])
        if row["search_reserved"]:
            await self.quota.refund_search(user_id=user_id, job_id=job_id)
        else:
            await self.db.execute(
                "UPDATE jobs SET quota_state='released' WHERE id=? AND quota_state='active'", (job_id,)
            )

    async def _finalize_cancelled(self) -> None:
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "SELECT id, user_id, search_reserved, quota_state FROM jobs "
                "WHERE status='queued' AND cancel_requested=1"
            )
            rows = [dict(row) for row in await cursor.fetchall()]
            await cursor.close()
            for row in rows:
                await conn.execute(
                    "UPDATE jobs SET status='cancelled', phase='cancelled', finished_at=? "
                    "WHERE id=? AND status='queued'",
                    (time.time(), row["id"]),
                )
        for row in rows:
            await self._release_cancelled(row)

    # --- Worker loop -----------------------------------------------------
    async def _worker_loop(self, lane: str, index: int) -> None:
        while not self._stopping:
            try:
                await self._finalize_cancelled()
            except Exception:  # pragma: no cover - defensive
                log.exception("cancel sweep failed on %s-%s", lane, index)
            try:
                job = await self._claim(lane)
            except Exception:  # pragma: no cover - defensive
                log.exception("claim failed on %s-%s", lane, index)
                await asyncio.sleep(2)
                continue
            if job is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=2.0)
                except TimeoutError:
                    pass
                continue
            await self._run_job(job)

    async def _claim(self, lane: str) -> dict[str, Any] | None:
        now = time.time()
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "SELECT * FROM jobs WHERE status='queued' AND lane=? AND cancel_requested=0 AND created_at<=? "
                "ORDER BY priority DESC, created_at ASC LIMIT 1",
                (lane, now),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return None
            cursor = await conn.execute(
                "UPDATE jobs SET status='running', started_at=?, attempts=attempts+1, phase='starting' "
                "WHERE id=? AND status='queued'",
                (now, row["id"]),
            )
            changed = cursor.rowcount
            await cursor.close()
            if changed != 1:
                return None
            job = dict(row)
            job["status"] = "running"
            job["attempts"] = int(row["attempts"]) + 1
            job["started_at"] = now
            return job

    async def _run_job(self, job: dict[str, Any]) -> None:
        job_id = str(job["id"])
        job_root = self.config.temp_root / "jobs"
        work_dir = job_root / job_id
        job_root.mkdir(parents=True, exist_ok=True)
        try:
            args = json.loads(job["args"] or "{}")
            if not isinstance(args, dict):
                args = {}
            work_dir.mkdir(parents=True, exist_ok=True)
            await self._dispatch(job, args, work_dir)
        except asyncio.CancelledError:
            await self._requeue_after_cancel(job)
            raise
        except ServiceError as exc:
            await self._handle_failure(job, exc.message, exc.retryable)
        except DeliveryError as exc:
            await self._handle_failure(job, exc.message, exc.retryable)
        except QuotaError as exc:
            await self._handle_failure(job, exc.message, False)
        except FetchError as exc:
            await self._handle_failure(job, exc.message, exc.retryable)
        except Exception:  # noqa: BLE001 - isolate worker failures
            log.exception("job %s (%s) crashed", job_id, job.get("kind"))
            await self._handle_failure(job, "خطای غیرمنتظره‌ای در پردازش درخواست رخ داد. لطفاً دوباره تلاش کنید.", False)
        else:
            await self.db.execute(
                "UPDATE jobs SET status='done', phase='done', finished_at=?, error=NULL WHERE id=?",
                (time.time(), job_id),
            )
        finally:
            safe_rmtree(work_dir, job_root)

    async def _requeue_after_cancel(self, job: dict[str, Any]) -> None:
        job_id = str(job["id"])
        user_id = int(job["user_id"])
        row = await self.db.fetchone("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,))
        cancelled = bool(row and row["cancel_requested"])
        if cancelled:
            await self.db.execute(
                "UPDATE jobs SET status='cancelled', phase='cancelled', finished_at=? "
                "WHERE id=? AND status='running'",
                (time.time(), job_id),
            )
        else:
            await self.db.execute(
                "UPDATE jobs SET status='queued', phase='queued', started_at=NULL "
                "WHERE id=? AND status='running'",
                (job_id,),
            )
        await self.quota.release_download(user_id=user_id, job_id=job_id)
        if cancelled:
            await self.quota.refund_search(user_id=user_id, job_id=job_id)

    async def _handle_failure(self, job: dict[str, Any], message: str, retryable: bool) -> None:
        job_id = str(job["id"])
        attempts = int(job["attempts"])
        max_attempts = int(job["max_attempts"])
        if retryable and attempts < max_attempts:
            delay = 6 * attempts
            await self.db.execute(
                "UPDATE jobs SET status='queued', phase='queued', started_at=NULL, error=?, "
                "created_at=created_at+? WHERE id=?",
                (message[:300], delay, job_id),
            )
            log.warning("job %s requeued after failure (%s/%s): %s", job_id, attempts, max_attempts, message)
            self.notify()
            return
        await self.quota.release_download(user_id=int(job["user_id"]), job_id=job_id)
        await self.quota.refund_search(user_id=int(job["user_id"]), job_id=job_id)
        await self.db.execute(
            "UPDATE jobs SET status='failed', phase='failed', finished_at=?, error=? WHERE id=?",
            (time.time(), message[:500], job_id),
        )
        log.warning("job %s failed permanently: %s", job_id, message)
        try:
            await self.delivery.send_text(int(job["chat_id"]), f"❌ {esc(message)}")
        except DeliveryError:
            pass

    async def cancel_job(self, job_id: str, user_id: int) -> str:
        now = time.time()
        async with self.db.tx() as conn:
            cursor = await conn.execute("SELECT * FROM jobs WHERE id=? AND user_id=?", (job_id, user_id))
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return "درخواست پیدا نشد."
            if row["status"] == "queued":
                await conn.execute(
                    "UPDATE jobs SET status='cancelled', phase='cancelled', finished_at=?, cancel_requested=1 "
                    "WHERE id=? AND status='queued'",
                    (now, job_id),
                )
                cancelled = True
            elif row["status"] == "running":
                await conn.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (job_id,))
                cancelled = False
            else:
                return "این درخواست دیگر در صف نیست."
        if cancelled:
            await self._release_cancelled(
                {
                    "id": job_id,
                    "user_id": user_id,
                    "search_reserved": row["search_reserved"],
                    "quota_state": row["quota_state"],
                }
            )
            return "درخواست از صف لغو شد."
        return "این درخواست در حال اجراست و به‌زودی تمام می‌شود."

    # --- Helpers ---------------------------------------------------------
    async def _choice(
        self,
        job: dict[str, Any],
        kind: str,
        payload: dict[str, Any],
        text: str,
        action: str,
        *,
        ttl: float = 3600,
    ) -> dict[str, Any]:
        cid = await self.db.add_choice(int(job["user_id"]), int(job["chat_id"]), kind, payload, ttl=ttl)
        return {"text": text[:60], "callback_data": f"c:{cid}:{action}"}

    async def _send(self, chat_id: int, text: str, keyboard: dict[str, Any] | None = None) -> None:
        await self.delivery.send_text(chat_id, text, keyboard)

    async def _thumbnail(self, url: str | None) -> bytes | None:
        if not safe_url(url):
            return None
        try:
            _, status, headers, body = await self.fetcher.fetch_bytes(url, max_bytes=1_500_000)
        except FetchError:
            return None
        if status != 200 or not body or len(body) > 1_500_000:
            return None
        ctype = headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype and not (ctype.startswith("image/") or ctype == "application/octet-stream"):
            return None
        return body

    async def _deliver_charged(
        self,
        job: dict[str, Any],
        path: Path,
        filename: str,
        *,
        kind: str,
        caption: str,
        caption_prefix: str = "",
    ) -> None:
        chat_id = int(job["chat_id"])
        user_id = int(job["user_id"])
        size = path.stat().st_size
        remaining = await self.quota.charge_download(user_id=user_id, job_id=str(job["id"]), size=size)
        final_caption = caption + f"\n📊 باقی‌مانده ترافیک: {format_bytes(remaining)}"
        try:
            await self.delivery.send_file_smart(
                chat_id, path, filename, kind=kind, caption=final_caption
            )
        except DeliveryError:
            await self.quota.release_download(user_id=user_id, job_id=str(job["id"]))
            raise

    # --- Dispatch --------------------------------------------------------
    async def _dispatch(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        kind = str(job["kind"])
        handler = getattr(self, f"_do_{kind}", None)
        if handler is None:
            raise ServiceError("این نوع درخواست پشتیبانی نمی‌شود.")
        await handler(job, args, work_dir)

    async def _fetch_thumbnails(self, urls: list[str | None]) -> list[bytes | None]:
        return list(await asyncio.gather(*(self._thumbnail(url) for url in urls)))

    async def _send_video_grid(
        self,
        job: dict[str, Any],
        items: list[dict[str, Any]],
        number_start: int,
        caption: str,
        nav_choices: list[tuple[str, dict[str, Any], str]],
    ) -> None:
        chat_id = int(job["chat_id"])
        thumbnails = await self._fetch_thumbnails(
            [
                video.get("thumbnail")
                or (f"https://i.ytimg.com/vi/{video['id']}/hqdefault.jpg" if video.get("id") else None)
                for video in items
            ]
        )
        image = build_video_grid(items, thumbnails)
        rows: list[list[dict[str, Any] | None]] = []
        row: list[dict[str, Any] | None] = []
        for offset, video in enumerate(items):
            number = number_start + offset
            button = await self._choice(
                job,
                "yt_video",
                {
                    "url": video["url"],
                    "title": str(video.get("title") or "بدون عنوان"),
                    "channel": str(video.get("channel") or "نامشخص"),
                },
                f"▶️ {number}",
                "fmt",
            )
            row.append(button)
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        nav: list[dict[str, Any] | None] = []
        for kind, payload, text in nav_choices:
            nav.append(await self._choice(job, kind, payload, text, "page"))
        if nav:
            rows.append(nav)
        await self.delivery.send_photo(chat_id, image, "youtube-results.jpg", caption, ikb(rows))

    async def _do_youtube_search(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        query = str(args.get("query") or "").strip()
        try:
            page = max(1, int(args.get("page") or 1))
        except (TypeError, ValueError):
            page = 1
        results = await self.youtube.search_videos(query, GRID_PAGE_SIZE * 3)
        total_pages = max(1, (len(results) + GRID_PAGE_SIZE - 1) // GRID_PAGE_SIZE)
        if page > total_pages:
            raise ServiceError("صفحه موردنظر در نتایج این جستجو وجود ندارد.")
        start = (page - 1) * GRID_PAGE_SIZE
        items = results[start : start + GRID_PAGE_SIZE]
        if not items:
            raise ServiceError("نتیجه‌ای برای این جستجو پیدا نشد.")
        nav_choices: list[tuple[str, dict[str, Any], str]] = []
        if page > 1:
            nav_choices.append(("yt_search", {"query": query, "page": page - 1}, "◀️ صفحه قبل"))
        if page < total_pages:
            nav_choices.append(("yt_search", {"query": query, "page": page + 1}, "صفحه بعد ➡️"))
        caption = (
            f"🔎 <b>نتایج ویدیو برای «{esc(query, 70)}»</b>\n"
            f"📄 صفحه {page} از {total_pages} • {len(items)} نتیجه\n"
            "برای دریافت ویدیو، شماره آن را انتخاب کنید."
        )
        await self._send_video_grid(job, items, start + 1, caption, nav_choices)

    async def _do_youtube_search_page(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        await self._do_youtube_search(job, args, work_dir)

    async def _do_youtube_channel_search(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        query = str(args.get("query") or "").strip()
        try:
            page = max(1, int(args.get("page") or 1))
        except (TypeError, ValueError):
            page = 1
        channels = await self.youtube.search_channels(query, GRID_PAGE_SIZE * 3)
        total_pages = max(1, (len(channels) + GRID_PAGE_SIZE - 1) // GRID_PAGE_SIZE)
        if page > total_pages:
            raise ServiceError("صفحه موردنظر در نتایج این جستجو وجود ندارد.")
        start = (page - 1) * GRID_PAGE_SIZE
        items = channels[start : start + GRID_PAGE_SIZE]
        if not items:
            raise ServiceError("کانالی با این نام پیدا نشد.")
        thumbnails = await self._fetch_thumbnails([channel.get("thumbnail") for channel in items])
        image = build_channel_grid(items, thumbnails)
        rows: list[list[dict[str, Any] | None]] = []
        row: list[dict[str, Any] | None] = []
        for offset, channel in enumerate(items):
            number = start + offset + 1
            button = await self._choice(
                job,
                "yt_channel",
                {"url": channel["url"], "title": channel["title"]},
                f"📺 {number}",
                "recent",
            )
            row.append(button)
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        nav: list[dict[str, Any] | None] = []
        if page > 1:
            nav.append(
                await self._choice(job, "yt_channel_search", {"query": query, "page": page - 1}, "◀️ صفحه قبل", "page")
            )
        if page < total_pages:
            nav.append(
                await self._choice(job, "yt_channel_search", {"query": query, "page": page + 1}, "صفحه بعد ➡️", "page")
            )
        if nav:
            rows.append(nav)
        caption = (
            f"📺 <b>کانال‌های پیدا‌شده برای «{esc(query, 70)}»</b>\n"
            f"📄 صفحه {page} از {total_pages} • {len(items)} کانال\n"
            "برای دیدن ویدیوهای اخیر، شماره کانال را انتخاب کنید."
        )
        await self.delivery.send_photo(chat_id, image, "youtube-channels.jpg", caption, ikb(rows))

    async def _do_youtube_channel_search_page(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        await self._do_youtube_channel_search(job, args, work_dir)

    async def _do_youtube_channel_recent(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        channel = str(args.get("channel") or "").strip()
        try:
            page = max(1, int(args.get("page") or 1))
        except (TypeError, ValueError):
            page = 1
        data = await self.youtube.channel_recent(channel, GRID_PAGE_SIZE * 3)
        videos = data["videos"]
        total_pages = max(1, (len(videos) + GRID_PAGE_SIZE - 1) // GRID_PAGE_SIZE)
        if page > total_pages:
            raise ServiceError("صفحه موردنظر در نتایج این جستجو وجود ندارد.")
        start = (page - 1) * GRID_PAGE_SIZE
        items = videos[start : start + GRID_PAGE_SIZE]
        if not items:
            raise ServiceError("ویدیوی تازه‌ای در این کانال پیدا نشد یا کانال خصوصی است.")
        nav_choices: list[tuple[str, dict[str, Any], str]] = []
        target = {"url": data["url"]}
        if page > 1:
            nav_choices.append(("yt_channel", {**target, "page": page - 1}, "◀️ صفحه قبل"))
        if page < total_pages:
            nav_choices.append(("yt_channel", {**target, "page": page + 1}, "صفحه بعد ➡️"))
        caption = (
            f"🎬 <b>{esc(data['channel'], 70)}</b>\n"
            f"📄 صفحه {page} از {total_pages} • {len(items)} ویدیو\n"
            "برای دریافت ویدیو، شماره آن را انتخاب کنید."
        )
        await self._send_video_grid(job, items, start + 1, caption, nav_choices)

    async def _do_youtube_channel_recent_page(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        await self._do_youtube_channel_recent(job, args, work_dir)

    async def _do_youtube_formats(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        url = str(args.get("url") or "")
        raw_qualities = str(await self.db.get_setting("allowed_qualities", "240,360,480,720") or "")
        qualities = []
        for piece in raw_qualities.replace("،", ",").split(","):
            piece = piece.strip()
            if piece.isdigit() and 144 <= int(piece) <= 2160:
                qualities.append(int(piece))
        if not qualities:
            qualities = list(ALLOWED_QUALITY_FALLBACK)
        max_duration = await self.db.get_int("max_yt_duration", 7200)
        max_download = await self.db.get_int("max_download_bytes", DEFAULT_MAX_DOWNLOAD_BYTES)
        info = await self.youtube.video_formats(url, allowed_qualities=qualities, max_duration=max_duration)
        rows: list[list[dict[str, Any] | None]] = []
        for option in info["video_options"]:
            estimate = option.get("estimate_bytes")
            size_text = f"~{format_bytes(estimate)}" if estimate else "حجم نامشخص"
            if estimate and estimate > max_download:
                size_text += " ⚠️"
            elif estimate and estimate > self.config.upload_limit:
                size_text += " 📦"
            button = await self._choice(
                job,
                "yt_format",
                {
                    "url": info["url"],
                    "title": info["title"],
                    "height": option["height"],
                    "label": option["label"],
                    "audio": False,
                    "estimate": estimate,
                },
                f"{option['label']} • {size_text}",
                "dl",
            )
            rows.append([button])
        if info.get("audio_option"):
            option = info["audio_option"]
            estimate = option.get("estimate_bytes")
            size_text = f"~{format_bytes(estimate)}" if estimate else "حجم نامشخص"
            if estimate and estimate > max_download:
                size_text += " ⚠️"
            elif estimate and estimate > self.config.upload_limit:
                size_text += " 📦"
            button = await self._choice(
                job,
                "yt_format",
                {
                    "url": info["url"],
                    "title": info["title"],
                    "height": 0,
                    "label": "صوت M4A",
                    "audio": True,
                    "estimate": estimate,
                },
                f"🎵 صوت M4A • {size_text}",
                "dl",
            )
            rows.append([button])
        if not rows:
            raise ServiceError("قالب قابل دانلودی برای این ویدیو پیدا نشد.")
        caption = (
            f"🎬 <b>{esc(info['title'], 90)}</b>\n"
            f"👤 {esc(info['channel'] or 'نامشخص', 50)}\n"
            f"⏱ {format_duration(info['duration'])}\n"
            f"📦 سقف حجم هر فایل: {format_bytes(self.config.upload_limit)}\n\n"
            "کیفیت یا صوت موردنظر را انتخاب کنید. حجم‌ها تقریبی‌اند و ممکن است کمی متفاوت باشند. "
            "فایل‌های بزرگ‌تر از سقف ارسال، به‌صورت ZIP چندبخشی ارسال می‌شوند."
        )
        keyboard = ikb(rows)
        photo = await self._thumbnail(info.get("thumbnail"))
        if photo:
            await self.delivery.send_photo(chat_id, photo, "thumb.jpg", caption, keyboard)
        else:
            await self._send(chat_id, caption, keyboard)

    async def _do_youtube_download(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        estimate = args.get("estimate")
        max_download = await self.db.get_int("max_download_bytes", DEFAULT_MAX_DOWNLOAD_BYTES)
        if isinstance(estimate, (int, float)) and estimate > max_download:
            raise ServiceError(
                f"حجم تقریبی این کیفیت ({format_bytes(estimate)}) از سقف مجاز دانلود "
                f"({format_bytes(max_download)}) بیشتر است. کیفیت پایین‌تری انتخاب کنید."
            )
        audio = bool(args.get("audio"))
        height = int(args.get("height") or 0) or None
        await self.db.execute("UPDATE jobs SET phase='downloading' WHERE id=?", (job["id"],))
        result = await self.youtube.download(
            str(args.get("url") or ""),
            work_dir,
            height=height,
            audio=audio,
            max_bytes=max_download,
        )
        title = str(args.get("title") or "").strip() or "ویدیوی یوتیوب"
        label = str(args.get("label") or ("صوت" if audio else f"{height or ''}p"))
        caption = f"🎬 <b>{esc(title, 90)}</b>\n🎚 {esc(label, 30)}\n📦 {format_bytes(result['size'])}"
        filename = f"video-{result.get('ext') or 'mp4'}" if not audio else "audio.m4a"
        # Use yt-dlp's actual output filename to keep the real extension.
        await self._deliver_charged(
            job, Path(result["path"]), Path(result["path"]).name or filename, kind=result["kind"], caption=caption
        )

    async def _do_telegram_recent(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        channel_input = str(args.get("channel") or "")
        limit = max(1, min(12, int(args.get("limit") or await self.db.get_int("max_tg_posts", 10))))
        media_budget = max(0, min(10, await self.db.get_int("max_tg_media", 8)))
        data = await self.telegram.recent_posts(channel_input, limit)
        header_kb = ikb([[url_button(f"📢 @{data['username']}", data["url"])]])
        await self._send(
            chat_id,
            f"📢 <b>{esc(data['title'], 70)}</b>\n{len(data['posts'])} پست اخیر از کانال @{esc(data['username'])}:",
            header_kb,
        )
        media_sent = 0
        media_failed = False
        for post in data["posts"]:
            link = safe_url(post.get("url"))
            link_kb = ikb([[url_button("مشاهده پست در تلگرام", link)]]) if link else None
            date = format_tehran(post.get("date")) if post.get("date") else "نامشخص"
            text = str(post.get("text") or "").strip()
            post_caption = f"🗓 {esc(date)}"
            if text:
                post_caption += "\n\n" + esc_multiline(text, 700)
            else:
                post_caption += f"\n📢 {esc(data['title'], 50)}"
            delivered = False
            blocked = False
            for media in post.get("media") or []:
                if media.get("type") not in {"photo", "video"}:
                    continue
                if media_sent >= media_budget:
                    blocked = True
                    break
                url = safe_url(media.get("url"))
                if not url:
                    continue
                tmp_path = work_dir / f"tg-{post['id']}-{media_sent}"
                try:
                    downloaded = await self.fetcher.download_to(url, tmp_path, max_bytes=self.config.upload_limit)
                except (FetchError, ServiceError):
                    media_failed = True
                    continue
                body = downloaded.path.read_bytes()
                if delivered:
                    if media.get("type") == "photo":
                        caption = f"🖼 تصویر از پست {esc(date)}"
                    else:
                        caption = f"🎬 ویدیو از پست {esc(date)} — {format_bytes(len(body))}"
                    keyboard = None
                else:
                    caption = post_caption
                    keyboard = link_kb
                try:
                    if media.get("type") == "photo":
                        ext = IMAGE_EXT.get(downloaded.content_type, "jpg")
                        await self.delivery.send_photo(
                            chat_id, body, f"post-{post['id']}.{ext}", caption, keyboard
                        )
                    else:
                        await self.delivery.api.send_video(
                            chat_id, body, f"post-{post['id']}.mp4", caption=caption,
                            reply_markup=keyboard,
                        )
                except DeliveryError as exc:
                    if exc.retryable:
                        raise
                    media_failed = True
                    continue
                except Exception as exc:  # noqa: BLE001 - convert Bale failures
                    from .api import BaleError

                    if isinstance(exc, BaleError) and exc.retryable:
                        raise DeliveryError("ارسال ویدیو در بله ناموفق بود.", retryable=True) from exc
                    media_failed = True
                    continue
                delivered = True
                media_sent += 1
            if not delivered and text:
                await self._send(chat_id, post_caption, link_kb)
            if blocked or media_sent >= media_budget:
                break
        if media_failed:
            await self._send(chat_id, "⚠️ دریافت یا ارسال برخی از رسانه‌های این پست‌ها ممکن نشد.")
        if media_budget and media_sent >= media_budget:
            await self._send(chat_id, "ℹ️ سقف رسانه‌های قابل ارسال در هر درخواست تکمیل شد؛ برای پست‌های قدیمی‌تر می‌توانید دوباره درخواست بدهید.")

    async def _do_web_search(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        query = str(args.get("query") or "")
        try:
            requested = int(args.get("limit") or await self.db.get_int("search_results", 8))
        except (TypeError, ValueError):
            requested = 8
        limit = max(8, min(10, requested))
        results = await self.search.search(query, limit)
        lines = [f"🌐 <b>نتایج جستجوی وب برای «{esc(query, 70)}»</b>\n"]
        buttons: list[dict[str, Any] | None] = []
        for index, item in enumerate(results, start=1):
            url = safe_url(item.get("url"))
            if not url:
                continue
            safe_href = html.escape(url, quote=True)
            plain_title = " ".join(str(item.get("title") or url).split())
            title = esc(plain_title, 100)
            snippet = esc(item.get("snippet") or "", 200)
            lines.append(f"{index}. <a href=\"{safe_href}\">{title}</a>\n{snippet}")
            if index <= limit:
                buttons.append(url_button(f"{index}. {plain_title[:38]}", url))
        lines.append("\n🔗 برای باز کردن هر نتیجه روی عنوان یا دکمه‌های زیر بزنید.")
        rows = [[button] for button in buttons]
        await self._send(chat_id, "\n\n".join(lines), ikb(rows) if rows else None)

    async def _do_github_search(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        query = str(args.get("query") or "")
        limit = max(1, min(10, int(args.get("limit") or 6)))
        repos = await self.github.search_repositories(query, limit)
        await self._send(chat_id, f"🐙 <b>مخزن‌های گیت‌هاب برای «{esc(query, 70)}»</b>")
        for repo in repos:
            full_name = repo["full_name"]
            view = await self._choice(job, "gh_repo", {"repo": full_name}, "📂 مشاهده مخزن", "open")
            zip_btn = await self._choice(job, "gh_repo", {"repo": full_name}, "⬇️ دانلود ZIP", "zip")
            caption = (
                f"📦 <b>{esc(full_name, 80)}</b>\n"
                f"⭐ {repo['stars']:,} ستاره • 🍴 زبان: {esc(repo['language'], 30)}\n"
                f"{esc(repo['description'] or 'بدون توضیح', 200)}"
            )
            await self._send(chat_id, caption, ikb([[view, zip_btn], [url_button("🌐 صفحه گیت‌هاب", repo["url"])]]))

    async def _do_github_repo(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        repo = str(args.get("repo") or "")
        info = await self.github.repo_info(repo)
        full_name = info["full_name"]
        zip_btn = await self._choice(job, "gh_repo", {"repo": full_name}, "⬇️ دانلود سورس ZIP", "zip")
        releases_btn = await self._choice(job, "gh_repo", {"repo": full_name}, "🏷 نسخه‌ها و فایل‌ها", "releases")
        browse_btn = await self._choice(job, "gh_browse", {"repo": full_name, "path": ""}, "📁 مرور فایل‌ها", "open")
        text = (
            f"📦 <b>{esc(full_name, 80)}</b>\n\n"
            f"{esc(info['description'], 250)}\n\n"
            f"⭐ {info['stars']:,} ستاره • 🍴 {info['forks']:,} فورک • 🐞 {info['issues']:,} ایشو\n"
            f"💻 {esc(info['language'], 30)} • 📜 {esc(info['license'], 30)} • 🌿 {esc(info['branch'], 40)}\n"
            f"💾 حجم تقریبی: {format_bytes(info['size_kb'] * 1024)}\n"
            f"🕓 آخرین به‌روزرسانی: {format_tehran(info['updated_at'])}"
        )
        keyboard = ikb([[browse_btn], [zip_btn, releases_btn], [url_button("🌐 صفحه گیت‌هاب", info["url"])]])
        await self._send(chat_id, text, keyboard)

    async def _do_github_browse(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        repo = str(args.get("repo") or "")
        path = str(args.get("path") or "").strip("/")
        entries = await self.github.list_dir(repo, path)
        dirs = [entry for entry in entries if entry["type"] == "dir"]
        files = [entry for entry in entries if entry["type"] != "dir"]
        rows: list[list[dict[str, Any] | None]] = []
        for entry in dirs[:24]:
            btn = await self._choice(
                job, "gh_browse", {"repo": repo, "path": entry["path"]},
                f"📁 {entry['name']}", "open",
            )
            rows.append([btn])
        for entry in files[:14]:
            btn = url_button(f"📄 {entry['name']} ({format_bytes(entry['size'])})", entry.get("download_url"))
            if btn:
                rows.append([btn])
        if path:
            parent = path.rsplit("/", 1)[0] if "/" in path else ""
            back = await self._choice(job, "gh_browse", {"repo": repo, "path": parent}, "⬆️ پوشه والد", "open")
            rows.append([back])
        rows.append([url_button("🌐 مشاهده در گیت‌هاب", f"https://github.com/{repo}/tree/{path}" if path else f"https://github.com/{repo}")])
        text = (
            f"📂 <b>{esc(repo, 60)}</b>\n"
            f"مسیر: <code>/{esc(path or '', 100)}</code>\n"
            f"📁 {len(dirs)} پوشه • 📄 {len(files)} فایل"
        )
        if len(dirs) > 24 or len(files) > 14:
            text += "\nℹ️ فقط بخشی از موارد این پوشه نمایش داده شده است."
        await self._send(chat_id, text, ikb(rows))

    async def _do_github_releases(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        repo = str(args.get("repo") or "")
        releases = await self.github.list_releases(repo, 6)
        if not releases:
            zip_btn = await self._choice(job, "gh_repo", {"repo": repo}, "⬇️ دانلود سورس ZIP", "zip")
            await self._send(chat_id, f"🏷 برای مخزن <b>{esc(repo, 60)}</b> نسخه‌ای ثبت نشده است.", ikb([[zip_btn]]))
            return
        rows: list[list[dict[str, Any] | None]] = []
        for release in releases:
            label = f"🏷 {release['tag']}"
            if release.get("prerelease"):
                label += " (پیش‌انتشار)"
            label += f" • {len(release['assets'])} فایل"
            button = await self._choice(job, "gh_release", {"repo": repo, "tag": release["tag"]}, label, "open")
            rows.append([button])
        repo_btn = await self._choice(job, "gh_repo", {"repo": repo}, "⬅️ بازگشت به مخزن", "open")
        rows.append([repo_btn])
        text = (
            f"🏷 <b>نسخه‌های مخزن {esc(repo, 60)}</b>\n"
            f"📄 {len(releases)} نسخه اخیر\n\n"
            "برای مشاهده فایل‌های هر نسخه، آن را انتخاب کنید."
        )
        await self._send(chat_id, text, ikb(rows))

    async def _do_github_release(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        repo = str(args.get("repo") or "")
        tag = str(args.get("tag") or "")
        max_download = await self.db.get_int("max_download_bytes", DEFAULT_MAX_DOWNLOAD_BYTES)
        releases = await self.github.list_releases(repo, 10)
        release = next((item for item in releases if item["tag"] == tag), None)
        if release is None:
            raise ServiceError("نسخه موردنظر در این مخزن پیدا نشد.")
        lines = [f"🏷 <b>{esc(tag, 60)}</b>"]
        meta = f"📦 {esc(repo, 60)}"
        if release.get("prerelease"):
            meta += " • <i>پیش‌انتشار</i>"
        if release.get("published_at"):
            meta += f"\n🕓 {format_tehran(release['published_at'])}"
        if release.get("name") and release["name"] != tag:
            meta += f"\n{esc(release['name'], 80)}"
        lines.append(meta)
        if release.get("body"):
            lines.extend(["", esc(release["body"], 300)])
        rows: list[list[dict[str, Any] | None]] = []
        for asset in release["assets"]:
            if asset["size"] > max_download:
                rows.append([{"text": f"🚫 {asset['name'][:42]} — بزرگ‌تر از سقف", "callback_data": "noop"}])
                continue
            btn = await self._choice(
                job,
                "gh_asset",
                {"repo": repo, "tag": tag, "name": asset["name"]},
                f"⬇️ {asset['name']} ({format_bytes(asset['size'])})",
                "dl",
            )
            rows.append([btn])
        if not release["assets"]:
            lines.extend(["", "<i>این نسخه فایل پیوست ندارد.</i>"])
        back = await self._choice(job, "gh_repo", {"repo": repo}, "⬅️ نسخه‌های دیگر", "releases")
        rows.append([back])
        page_btn = url_button("🌐 صفحه نسخه در گیت‌هاب", f"https://github.com/{repo}/releases/tag/{quote(tag, safe='')}")
        if page_btn:
            rows.append([page_btn])
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    async def _do_github_zip(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        repo = str(args.get("repo") or "")
        ref = args.get("ref") or None
        max_download = await self.db.get_int("max_download_bytes", DEFAULT_MAX_DOWNLOAD_BYTES)
        await self.db.execute("UPDATE jobs SET phase='downloading' WHERE id=?", (job["id"],))
        result = await self.github.download_archive(repo, ref, work_dir, max_download)
        await self._deliver_charged(
            job, Path(result["path"]), result["filename"], kind="document",
            caption=f"📦 <b>{esc(result['title'], 70)}</b>\n🗜 آرشیو سورس",
        )

    async def _do_github_asset(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        max_download = await self.db.get_int("max_download_bytes", DEFAULT_MAX_DOWNLOAD_BYTES)
        await self.db.execute("UPDATE jobs SET phase='downloading' WHERE id=?", (job["id"],))
        result = await self.github.download_asset(
            str(args.get("repo") or ""), str(args.get("tag") or ""), str(args.get("name") or ""),
            work_dir, max_download,
        )
        await self._deliver_charged(
            job, Path(result["path"]), result["filename"], kind="document",
            caption=f"📦 <b>{esc(result['title'], 70)}</b>\n📄 {esc(result['filename'], 70)}",
        )

    async def _do_url_file(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        url = str(args.get("url") or "")
        if not url.startswith(("http://", "https://")):
            raise ServiceError("نشانی فایل باید با http یا https شروع شود.")
        max_download = await self.db.get_int("max_download_bytes", DEFAULT_MAX_DOWNLOAD_BYTES)
        await self.db.execute("UPDATE jobs SET phase='downloading' WHERE id=?", (job["id"],))
        dest = work_dir / "download.bin"
        result = await self.fetcher.download_to(url, dest, max_bytes=max_download)
        if result.size <= 0:
            raise ServiceError("فایل دریافتی خالی بود.")
        filename = result.filename or "download.bin"
        host = urlsplit(result.url).hostname or ""
        await self._deliver_charged(
            job, result.path, filename, kind="document",
            caption=f"📥 <b>{esc(filename, 70)}</b>\n🌐 {esc(host, 50)}\n📦 {format_bytes(result.size)}",
        )

    async def _do_webpage(self, job: dict[str, Any], args: dict[str, Any], work_dir: Path) -> None:
        chat_id = int(job["chat_id"])
        url = str(args.get("url") or "")
        page = await self.reader.read(url)
        text = page["text"]
        preview = text[:1100].strip()
        suffix = "\n…" if len(text) > len(preview) else ""
        body = f"📄 <b>{esc(page['title'], 90)}</b>\n\n{esc_multiline(preview, 1100)}{suffix}"
        keyboard = ikb([[url_button("🌐 باز کردن صفحه", page["url"])]])
        await self._send(chat_id, body, keyboard)
        page_file = work_dir / "page.txt"
        page_file.write_text(f"{page['title']}\n{page['url']}\n\n{text}\n", encoding="utf-8")
        await self.delivery.send_file_smart(
            chat_id, page_file, "page.txt", kind="document",
            caption=f"📄 <b>{esc(page['title'], 70)}</b>\n📝 متن کامل صفحه • {format_bytes(page_file.stat().st_size)}",
        )
