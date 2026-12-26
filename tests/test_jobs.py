from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from bale_bot.delivery import DeliveryError
from bale_bot.http import DownloadResult, FetchError
from bale_bot.jobs import JobManager
from bale_bot.quota import QuotaService
from bale_bot.services.errors import ServiceError


class FakeJobsFetcher:
    def __init__(self) -> None:
        self.bytes_responses: dict[str, tuple[str, int, dict[str, str], bytes] | Exception] = {}
        self.byte_calls: list[tuple[str, int]] = []
        self.downloads: dict[str, bytes | Exception] = {}
        self.download_calls: list[tuple[str, Path]] = []

    async def fetch_bytes(self, url: str, *, max_bytes: int = 0, **_: object):
        self.byte_calls.append((url, max_bytes))
        response = self.bytes_responses.get(url)
        if response is None:
            raise FetchError("network unavailable")
        if isinstance(response, Exception):
            raise response
        return response

    async def download_to(self, url: str, dest: Path, *, max_bytes: int = 0, **_: object) -> DownloadResult:
        self.download_calls.append((url, dest))
        payload = self.downloads.get(url)
        if payload is None:
            raise FetchError("not found", status=404)
        if isinstance(payload, Exception):
            raise payload
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        path = urlsplit(url).path
        filename = path.rsplit("/", 1)[-1] or dest.name
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        content_type = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "mp4": "video/mp4"}.get(
            ext, "application/octet-stream"
        )
        return DownloadResult(
            url=url, path=dest, filename=filename, content_type=content_type, size=len(payload)
        )


class FakeVideoAPI:
    def __init__(self) -> None:
        self.videos: list[dict] = []

    async def send_video(self, chat_id: int, video: bytes, filename: str = "", caption: str = "", **kwargs):
        self.videos.append(
            {"chat_id": chat_id, "video": video, "filename": filename, "caption": caption, **kwargs}
        )
        return {"message_id": 1}


class FakeJobDelivery:
    def __init__(self) -> None:
        self.texts: list[dict] = []
        self.photos: list[dict] = []
        self.files: list[dict] = []
        self.fail_smart: DeliveryError | None = None
        self.api = FakeVideoAPI()

    async def send_text(self, chat_id: int, text: str, keyboard=None) -> None:
        self.texts.append({"chat_id": chat_id, "text": text, "keyboard": keyboard})

    async def send_photo(self, chat_id: int, photo: bytes, filename: str = "", caption: str = "", keyboard=None):
        self.photos.append(
            {
                "chat_id": chat_id,
                "photo": photo,
                "filename": filename,
                "caption": caption,
                "keyboard": keyboard,
            }
        )

    async def send_file_smart(
        self,
        chat_id: int,
        path: Path,
        filename: str,
        *,
        title: str = "",
        kind: str = "document",
        caption: str | None = None,
        keyboard=None,
        extra_caption=None,
    ) -> None:
        if self.fail_smart is not None:
            raise self.fail_smart
        self.files.append(
            {
                "chat_id": chat_id,
                "path": Path(path),
                "filename": filename,
                "title": title,
                "kind": kind,
                "caption": caption,
                "keyboard": keyboard,
            }
        )


def make_manager(db, make_config, **overrides: object):
    config = make_config(**overrides)
    quota = QuotaService(db)
    fetcher = FakeJobsFetcher()
    delivery = FakeJobDelivery()
    manager = JobManager(db, config, quota, fetcher, delivery)  # type: ignore[arg-type]
    return manager, quota, fetcher, delivery


async def _user(db, user_id: int) -> dict:
    row = await db.fetchone("SELECT * FROM users WHERE id=?", (user_id,))
    assert row is not None
    return row


async def _wait_status(db, job_id: str, expected: set[str], timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    row = None
    while time.monotonic() < deadline:
        row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
        if row is not None and row["status"] in expected:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} did not reach {expected}; last={row}")


async def test_cancel_queued_search_refunds_quota(db, make_config):
    manager, quota, _, _ = make_manager(db, make_config)
    job_id, created = await quota.admit_job(
        user_id=501, chat_id=501, kind="web_search", args={"query": "x"}, lane="metadata"
    )
    assert created is True
    assert (await _user(db, 501))["search_used"] == 1

    assert await manager.cancel_job(job_id, 999) == "درخواست پیدا نشد."
    assert await manager.cancel_job(job_id, 501) == "درخواست از صف لغو شد."
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["status"] == "cancelled"
    assert row["phase"] == "cancelled"
    assert row["finished_at"] is not None
    assert row["quota_state"] == "released"
    assert (await _user(db, 501))["search_used"] == 0
    assert await manager.cancel_job(job_id, 501) == "این درخواست دیگر در صف نیست."


async def test_finalize_cancelled_sweep_releases_quota(db, make_config):
    manager, quota, _, _ = make_manager(db, make_config)
    search_job, _ = await quota.admit_job(
        user_id=540, chat_id=540, kind="web_search", args={"query": "s"}, lane="metadata"
    )
    await db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (search_job,))
    await quota.grant_premium(541, days=30, source="test", reference="ref-541")
    download_job, _ = await quota.admit_job(
        user_id=541, chat_id=541, kind="github_zip", args={"repo": "a/b"}, lane="download"
    )
    await db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (download_job,))

    await manager._finalize_cancelled()

    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (search_job,))
    assert row["status"] == "cancelled" and row["phase"] == "cancelled"
    assert row["finished_at"] is not None and row["quota_state"] == "released"
    assert (await _user(db, 540))["search_used"] == 0
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (download_job,))
    assert row["status"] == "cancelled" and row["quota_state"] == "released"

    await manager._finalize_cancelled()
    assert (await _user(db, 540))["search_used"] == 0


async def test_recover_requeues_fails_exhausted_and_cleans_cancel_requests(db, make_config):
    manager, quota, _, delivery = make_manager(db, make_config)
    requeue, _ = await quota.admit_job(
        user_id=530, chat_id=530, kind="web_search", args={"query": "a"}, lane="metadata"
    )
    await db.execute("UPDATE jobs SET status='running', attempts=1 WHERE id=?", (requeue,))
    failed, _ = await quota.admit_job(
        user_id=531, chat_id=531, kind="web_search", args={"query": "b"}, lane="metadata"
    )
    await db.execute("UPDATE jobs SET status='running', attempts=2 WHERE id=?", (failed,))
    cancelled, _ = await quota.admit_job(
        user_id=532, chat_id=532, kind="web_search", args={"query": "c"}, lane="metadata"
    )
    await db.execute("UPDATE jobs SET cancel_requested=1 WHERE id=?", (cancelled,))

    await manager._recover()

    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (requeue,))
    assert row["status"] == "queued" and row["phase"] == "queued" and row["started_at"] is None
    assert row["quota_state"] == "active"
    assert (await _user(db, 530))["search_used"] == 1

    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (failed,))
    assert row["status"] == "failed" and row["error"] == "interrupted by restart"
    assert row["quota_state"] == "released"
    assert (await _user(db, 531))["search_used"] == 0

    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (cancelled,))
    assert row["status"] == "cancelled" and row["phase"] == "cancelled"
    assert row["quota_state"] == "released"
    assert (await _user(db, 532))["search_used"] == 0

    assert len(delivery.texts) == 1
    notice = delivery.texts[0]
    assert notice["chat_id"] == 531
    assert "❌" in notice["text"] and "راه‌اندازی مجدد" in notice["text"]


async def test_running_cancel_finalizes_with_refund(db, make_config):
    manager, quota, _, _ = make_manager(db, make_config)
    job_id, _ = await quota.admit_job(
        user_id=550, chat_id=550, kind="web_search", args={"query": "r"}, lane="metadata"
    )
    job = await manager._claim("metadata")
    assert job is not None and job["id"] == job_id
    assert job["attempts"] == 1

    assert await manager.cancel_job(job_id, 550) == "این درخواست در حال اجراست و به‌زودی تمام می‌شود."
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["status"] == "running" and row["cancel_requested"] == 1

    await manager._requeue_after_cancel(job)
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["status"] == "cancelled" and row["phase"] == "cancelled"
    assert row["finished_at"] is not None and row["quota_state"] == "released"
    assert (await _user(db, 550))["search_used"] == 0


async def test_requeue_without_cancel_keeps_search_charge(db, make_config):
    manager, quota, _, _ = make_manager(db, make_config)
    job_id, _ = await quota.admit_job(
        user_id=551, chat_id=551, kind="web_search", args={"query": "r"}, lane="metadata"
    )
    job = await manager._claim("metadata")
    assert job is not None
    await manager._requeue_after_cancel(job)
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["status"] == "queued" and row["phase"] == "queued" and row["started_at"] is None
    assert row["quota_state"] == "active"
    assert (await _user(db, 551))["search_used"] == 1


async def test_worker_runs_web_search_job(db, make_config):
    manager, quota, _, delivery = make_manager(db, make_config)
    results = [
        {"title": f"Result {index}", "url": f"https://example.com/{index}", "snippet": f"snippet {index}"}
        for index in range(1, 9)
    ] + [{"title": "Bad", "url": "javascript:alert(1)", "snippet": "bad"}]

    async def search(query: str, limit: int):
        assert query == "hello"
        assert limit == 8
        return results

    manager.search.search = search  # type: ignore[method-assign]
    job_id, _ = await quota.admit_job(
        user_id=510, chat_id=510, kind="web_search", args={"query": "hello"}, lane="metadata"
    )
    await manager.start()
    try:
        manager.notify()
        row = await _wait_status(db, job_id, {"done", "failed"})
    finally:
        await manager.stop(grace=1.0)
    assert row["status"] == "done" and row["error"] is None
    assert row["finished_at"] is not None
    assert (await _user(db, 510))["search_used"] == 1

    sent = delivery.texts[-1]
    assert sent["chat_id"] == 510
    assert "hello" in sent["text"]
    assert '<a href="https://example.com/1">Result 1</a>' in sent["text"]
    assert '<a href="https://example.com/8">Result 8</a>' in sent["text"]
    assert "javascript" not in sent["text"]
    rows = sent["keyboard"]["inline_keyboard"]
    assert len(rows) == 8
    assert rows[0][0]["url"] == "https://example.com/1"
    assert rows[0][0]["text"] == "1. Result 1"
    assert rows[7][0]["text"] == "8. Result 8"


async def test_web_search_job_enforces_minimum_eight_results(db, make_config, tmp_path):
    manager, _, _, delivery = make_manager(db, make_config)
    requested: list[int] = []
    results = [
        {"title": f"Result {index}", "url": f"https://example.com/{index}", "snippet": f"snippet {index}"}
        for index in range(1, 11)
    ]

    async def search(query: str, limit: int):
        requested.append(limit)
        return results[:limit]

    manager.search.search = search  # type: ignore[method-assign]
    await db.set_setting("search_results", 2)
    job = {"id": "jws", "user_id": 515, "chat_id": 515}
    await manager._do_web_search(job, {"query": "hello", "limit": 2}, tmp_path)
    assert requested == [8]
    assert len(delivery.texts[-1]["keyboard"]["inline_keyboard"]) == 8

    await manager._do_web_search(job, {"query": "hello", "limit": 25}, tmp_path)
    assert requested[-1] == 10


async def test_retryable_failure_delays_claim_and_then_succeeds(db, make_config):
    manager, quota, _, delivery = make_manager(db, make_config)
    calls = {"n": 0}

    async def search(query: str, limit: int):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ServiceError("سرویس موقتاً در دسترس نیست.", retryable=True)
        return [{"title": "ok", "url": "https://example.com/a", "snippet": ""}]

    manager.search.search = search  # type: ignore[method-assign]
    job_id, _ = await quota.admit_job(
        user_id=511, chat_id=511, kind="web_search", args={"query": "retry"}, lane="metadata"
    )
    job = await manager._claim("metadata")
    assert job is not None and job["id"] == job_id and job["attempts"] == 1

    await manager._run_job(job)
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["status"] == "queued"
    assert row["attempts"] == 1
    assert row["error"] == "سرویس موقتاً در دسترس نیست."
    assert row["created_at"] >= time.time() + 4
    assert await manager._claim("metadata") is None

    await db.execute("UPDATE jobs SET created_at=created_at-60 WHERE id=?", (job_id,))
    job = await manager._claim("metadata")
    assert job is not None and job["id"] == job_id and job["attempts"] == 2
    await manager._run_job(job)
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["status"] == "done" and row["error"] is None
    assert (await _user(db, 511))["search_used"] == 1
    assert delivery.texts and delivery.texts[-1]["keyboard"] is not None


async def test_permanent_failure_refunds_search_and_notifies(db, make_config):
    manager, quota, _, delivery = make_manager(db, make_config)

    async def search(query: str, limit: int):
        raise ServiceError("جستجو ناموفق بود.", retryable=False)

    manager.search.search = search  # type: ignore[method-assign]
    job_id, _ = await quota.admit_job(
        user_id=512, chat_id=512, kind="web_search", args={"query": "bad"}, lane="metadata"
    )
    job = await manager._claim("metadata")
    assert job is not None
    await manager._run_job(job)
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["status"] == "failed"
    assert row["error"] == "جستجو ناموفق بود."
    assert row["quota_state"] == "released"
    assert (await _user(db, 512))["search_used"] == 0
    assert len(delivery.texts) == 1
    assert "❌" in delivery.texts[0]["text"]
    assert "جستجو ناموفق بود." in delivery.texts[0]["text"]


async def test_youtube_formats_keyboard_estimates_and_audio_option(db, make_config):
    manager, quota, fetcher, delivery = make_manager(db, make_config, upload_limit=1_000_000)
    fetcher.bytes_responses["https://img.example.com/t.jpg"] = (
        "",
        200,
        {"Content-Type": "image/jpeg"},
        b"IMG",
    )

    async def video_formats(url: str, allowed_qualities: list[int], max_duration: int):
        assert allowed_qualities == [240, 360, 480, 720]
        assert max_duration == 7200
        return {
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "Test <Video>",
            "channel": "Chan",
            "duration": 125,
            "thumbnail": "https://img.example.com/t.jpg",
            "video_options": [
                {"height": 1080, "label": "1080p", "estimate_bytes": 2_500_000},
                {"height": 720, "label": "720p", "estimate_bytes": 800_000},
                {"height": 360, "label": "360p", "estimate_bytes": None},
            ],
            "audio_option": {"label": "صوت (M4A)", "estimate_bytes": 2_000_000, "ext": "m4a"},
        }

    manager.youtube.video_formats = video_formats  # type: ignore[method-assign]
    job = {"id": "j1", "user_id": 520, "chat_id": 520}
    await manager._do_youtube_formats(job, {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}, Path("."))

    assert delivery.photos
    photo = delivery.photos[-1]
    assert "Test &lt;Video&gt;" in photo["caption"]
    assert "سقف حجم هر فایل" in photo["caption"]
    assert "ZIP چندبخشی" in photo["caption"]
    rows = photo["keyboard"]["inline_keyboard"]
    labels = [row[0]["text"] for row in rows]
    assert len(rows) == 4
    assert labels[0].startswith("1080p") and "📦" in labels[0] and "⚠️" not in labels[0]
    assert labels[1].startswith("720p") and "📦" not in labels[1] and "⚠️" not in labels[1]
    assert labels[2].startswith("360p") and "حجم نامشخص" in labels[2]
    assert labels[3].startswith("🎵 صوت M4A") and "📦" in labels[3]
    assert rows[0][0]["callback_data"].startswith("c:")
    assert rows[3][0]["callback_data"].endswith(":dl")

    first_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[0][0]["callback_data"].split(":")[1],)
    )
    payload = json.loads(first_choice["payload"])
    assert first_choice["kind"] == "yt_format"
    assert payload["height"] == 1080 and payload["audio"] is False
    assert payload["estimate"] == 2_500_000
    audio_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[3][0]["callback_data"].split(":")[1],)
    )
    audio_payload = json.loads(audio_choice["payload"])
    assert audio_payload["audio"] is True and audio_payload["height"] == 0


async def test_youtube_formats_without_thumbnail_falls_back_to_text(db, make_config):
    manager, quota, fetcher, delivery = make_manager(db, make_config)

    async def video_formats(url: str, allowed_qualities: list[int], max_duration: int):
        return {
            "url": url,
            "title": "Plain",
            "channel": "",
            "duration": 10,
            "thumbnail": None,
            "video_options": [{"height": 480, "label": "480p", "estimate_bytes": 100_000}],
            "audio_option": None,
        }

    manager.youtube.video_formats = video_formats  # type: ignore[method-assign]
    job = {"id": "j2", "user_id": 521, "chat_id": 521}
    await manager._do_youtube_formats(job, {"url": "https://youtu.be/aaaaaaaaaaa"}, Path("."))
    assert delivery.photos == []
    sent = delivery.texts[-1]
    assert "Plain" in sent["text"]
    assert sent["keyboard"]["inline_keyboard"][0][0]["text"].startswith("480p")
    assert fetcher.byte_calls == []

    async def empty_formats(url: str, allowed_qualities: list[int], max_duration: int):
        return {
            "url": url,
            "title": "Nothing",
            "channel": "",
            "duration": 10,
            "thumbnail": None,
            "video_options": [],
            "audio_option": None,
        }

    manager.youtube.video_formats = empty_formats  # type: ignore[method-assign]
    with pytest.raises(ServiceError, match="قالب قابل دانلودی"):
        await manager._do_youtube_formats(job, {"url": "https://youtu.be/aaaaaaaaaaa"}, Path("."))


async def test_youtube_download_rejects_estimate_over_download_limit(db, make_config):
    manager, quota, _, _ = make_manager(db, make_config, upload_limit=1_000_000)
    await db.set_setting("max_download_bytes", 3_000_000)
    called = False

    async def download(*args: object, **kwargs: object):
        nonlocal called
        called = True
        raise AssertionError("download must not run for an oversized estimate")

    manager.youtube.download = download  # type: ignore[method-assign]
    job = {"id": "j3", "user_id": 522, "chat_id": 522}
    with pytest.raises(ServiceError, match="از سقف مجاز دانلود"):
        await manager._do_youtube_download(
            job,
            {"url": "https://youtu.be/aaaaaaaaaaa", "height": 720, "estimate": 5_000_000},
            Path("."),
        )
    assert called is False


async def test_youtube_download_allows_quality_over_upload_limit_for_parts(db, make_config, tmp_path):
    manager, quota, _, delivery = make_manager(db, make_config, upload_limit=1_000_000)
    await quota.grant_premium(703, days=30, source="test", reference="ref-703")
    job_id, _ = await quota.admit_job(
        user_id=703, chat_id=703, kind="youtube_download", args={"url": "x"}, lane="download"
    )
    job = await manager._claim("download")
    assert job is not None
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    out = work_dir / "big.mp4"
    out.write_bytes(b"x" * 2048)
    captured: dict[str, int] = {}

    async def download(url: str, dest_dir: Path, height=None, audio=False, max_bytes=0):
        captured["max_bytes"] = max_bytes
        return {"path": str(out), "size": 2048, "kind": "video", "ext": "mp4"}

    manager.youtube.download = download  # type: ignore[method-assign]
    await manager._do_youtube_download(
        job,
        {
            "url": "https://youtu.be/dQw4w9WgXcQ",
            "title": "Big Clip",
            "height": 1080,
            "label": "1080p",
            "estimate": 2_500_000,
        },
        work_dir,
    )
    assert captured["max_bytes"] == 1_610_612_736
    sent = delivery.files[-1]
    assert sent["filename"] == "big.mp4"
    assert sent["kind"] == "video"


async def test_youtube_download_success_charges_and_sends_file(db, make_config, tmp_path):
    manager, quota, _, delivery = make_manager(db, make_config)
    await quota.grant_premium(702, days=30, source="test", reference="ref-702")
    job_id, _ = await quota.admit_job(
        user_id=702, chat_id=702, kind="youtube_download", args={"url": "x"}, lane="download"
    )
    job = await manager._claim("download")
    assert job is not None
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    out = work_dir / "dQw4w9WgXcQ.mp4"

    async def download(url: str, dest_dir: Path, height=None, audio=False, max_bytes=0):
        out.write_bytes(b"x" * 2048)
        return {"path": str(out), "size": 2048, "kind": "video", "ext": "mp4"}

    manager.youtube.download = download  # type: ignore[method-assign]
    await manager._do_youtube_download(
        job,
        {
            "url": "https://youtu.be/dQw4w9WgXcQ",
            "title": "My Clip",
            "height": 720,
            "label": "720p",
            "estimate": 2000,
        },
        work_dir,
    )
    sent = delivery.files[-1]
    assert sent["filename"] == "dQw4w9WgXcQ.mp4"
    assert sent["kind"] == "video"
    assert "My Clip" in sent["caption"] and "720p" in sent["caption"]
    assert "باقی‌مانده ترافیک" in sent["caption"]
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["phase"] == "downloading"
    assert row["quota_state"] == "settled" and row["bytes_used"] == 2048


async def test_deliver_charged_releases_on_delivery_error(db, make_config, tmp_path):
    manager, quota, _, delivery = make_manager(db, make_config)
    await quota.grant_premium(701, days=30, source="test", reference="ref-701")
    job_id, _ = await quota.admit_job(
        user_id=701, chat_id=701, kind="youtube_download", args={"url": "x"}, lane="download"
    )
    job = await manager._claim("download")
    assert job is not None
    path = tmp_path / "video.mp4"
    path.write_bytes(b"v" * 1000)

    delivery.fail_smart = DeliveryError("ارسال ناموفق بود.", retryable=False)
    with pytest.raises(DeliveryError):
        await manager._deliver_charged(job, path, "video.mp4", kind="video", caption="🎬 <b>t</b>")
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["quota_state"] == "released"
    assert row["bytes_used"] == 0

    delivery.fail_smart = None
    await manager._deliver_charged(job, path, "video.mp4", kind="video", caption="🎬 <b>t</b>")
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["quota_state"] == "settled"
    assert row["bytes_used"] == 1000
    sent = delivery.files[-1]
    assert sent["filename"] == "video.mp4" and sent["kind"] == "video"
    assert "باقی‌مانده ترافیک" in sent["caption"]


async def test_url_file_downloads_and_rejects_bad_input(db, make_config, tmp_path):
    manager, quota, fetcher, delivery = make_manager(db, make_config)
    await quota.grant_premium(703, days=30, source="test", reference="ref-703")
    job_id, _ = await quota.admit_job(
        user_id=703,
        chat_id=703,
        kind="url_file",
        args={"url": "https://example.com/files/report.pdf"},
        lane="download",
    )
    job = await manager._claim("download")
    assert job is not None
    work_dir = tmp_path / "wf"
    work_dir.mkdir()
    fetcher.downloads["https://example.com/files/report.pdf"] = b"%PDF-1.4 data"

    await manager._do_url_file(job, {"url": "https://example.com/files/report.pdf"}, work_dir)
    sent = delivery.files[-1]
    assert sent["filename"] == "report.pdf"
    assert "example.com" in sent["caption"]
    row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
    assert row["quota_state"] == "settled"
    assert row["bytes_used"] == len(b"%PDF-1.4 data")

    with pytest.raises(ServiceError, match="http"):
        await manager._do_url_file({"id": "jx", "user_id": 703, "chat_id": 703}, {"url": "ftp://example.com/x"}, work_dir)

    fetcher.downloads["https://example.com/empty.bin"] = b""
    with pytest.raises(ServiceError, match="خالی"):
        await manager._do_url_file(
            {"id": "jy", "user_id": 703, "chat_id": 703},
            {"url": "https://example.com/empty.bin"},
            work_dir,
        )


async def test_webpage_preview_and_text_file(db, make_config, tmp_path):
    manager, quota, _, delivery = make_manager(db, make_config)

    async def read(url: str):
        return {"url": url, "title": "Page <Title>", "text": "Line one\nLine two"}

    manager.reader.read = read  # type: ignore[method-assign]
    work_dir = tmp_path / "web"
    work_dir.mkdir()
    job = {"id": "jw", "user_id": 704, "chat_id": 704}
    await manager._do_webpage(job, {"url": "https://example.com/post"}, work_dir)

    preview = delivery.texts[-1]
    assert "Page &lt;Title&gt;" in preview["text"]
    assert "Line one" in preview["text"]
    assert preview["keyboard"]["inline_keyboard"][0][0]["url"] == "https://example.com/post"
    sent = delivery.files[-1]
    assert sent["filename"] == "page.txt" and sent["kind"] == "document"
    content = sent["path"].read_text(encoding="utf-8")
    assert content.startswith("Page <Title>\nhttps://example.com/post\n\nLine one")


async def test_telegram_recent_combines_post_text_with_media(db, make_config, tmp_path):
    manager, quota, fetcher, delivery = make_manager(db, make_config)
    await db.set_setting("max_tg_media", 2)
    posts = [
        {
            "id": "11",
            "date": "2026-12-25T10:00:00+00:00",
            "url": "https://t.me/demo/11",
            "text": "سلام\nخط دوم",
            "media": [{"type": "photo", "url": "https://cdn.example.com/p1.jpg", "thumb": None}],
        },
        {
            "id": "10",
            "date": "2026-12-24T09:00:00+00:00",
            "url": "https://t.me/demo/10",
            "text": "",
            "media": [{"type": "video", "url": "https://cdn.example.com/v1.mp4", "thumb": None}],
        },
        {
            "id": "9",
            "date": "2026-12-23T08:00:00+00:00",
            "url": "https://t.me/demo/9",
            "text": "should be cut",
            "media": [],
        },
    ]

    async def recent_posts(channel_input: str, limit: int):
        return {"username": "demo", "title": "Demo Channel", "url": "https://t.me/demo", "posts": posts}

    manager.telegram.recent_posts = recent_posts  # type: ignore[method-assign]
    fetcher.downloads["https://cdn.example.com/p1.jpg"] = b"JPEGDATA"
    fetcher.downloads["https://cdn.example.com/v1.mp4"] = b"MP4DATA"
    work_dir = tmp_path / "tg"
    work_dir.mkdir()
    job = {"id": "jt", "user_id": 705, "chat_id": 705}
    await manager._do_telegram_recent(job, {"channel": "@demo"}, work_dir)

    header = delivery.texts[0]
    assert "Demo Channel" in header["text"]
    assert header["keyboard"]["inline_keyboard"][0][0]["url"] == "https://t.me/demo"

    assert len(delivery.texts) == 2
    budget_note = delivery.texts[1]
    assert "سقف رسانه‌های قابل ارسال" in budget_note["text"]

    assert len(delivery.photos) == 1
    photo = delivery.photos[0]
    assert photo["filename"] == "post-11.jpg"
    assert "سلام\nخط دوم" in photo["caption"]
    assert photo["keyboard"]["inline_keyboard"][0][0]["url"] == "https://t.me/demo/11"

    assert len(delivery.api.videos) == 1
    video = delivery.api.videos[0]
    assert video["filename"] == "post-10.mp4"
    assert "Demo Channel" in video["caption"]
    assert video["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://t.me/demo/10"

    assert "should be cut" not in " ".join(item["text"] for item in delivery.texts)
    assert not any("⚠️" in item["text"] for item in delivery.texts)


async def test_telegram_recent_extra_media_and_text_fallbacks(db, make_config, tmp_path):
    manager, quota, fetcher, delivery = make_manager(db, make_config)
    await db.set_setting("max_tg_media", 3)
    posts = [
        {
            "id": "21",
            "date": "2026-12-25T10:00:00+00:00",
            "url": "https://t.me/demo/21",
            "text": "متن پست اول",
            "media": [
                {"type": "photo", "url": "https://cdn.example.com/a.jpg", "thumb": None},
                {"type": "photo", "url": "https://cdn.example.com/b.jpg", "thumb": None},
            ],
        },
        {
            "id": "20",
            "date": "2026-12-24T09:00:00+00:00",
            "url": "https://t.me/demo/20",
            "text": "متن پست دوم",
            "media": [{"type": "photo", "url": "https://cdn.example.com/missing.jpg", "thumb": None}],
        },
        {
            "id": "19",
            "date": "2026-12-23T08:00:00+00:00",
            "url": "https://t.me/demo/19",
            "text": "فقط متن",
            "media": [],
        },
    ]

    async def recent_posts(channel_input: str, limit: int):
        return {"username": "demo", "title": "Demo Channel", "url": "https://t.me/demo", "posts": posts}

    manager.telegram.recent_posts = recent_posts  # type: ignore[method-assign]
    fetcher.downloads["https://cdn.example.com/a.jpg"] = b"AAA"
    fetcher.downloads["https://cdn.example.com/b.jpg"] = b"BBB"
    work_dir = tmp_path / "tg2"
    work_dir.mkdir()
    job = {"id": "jt2", "user_id": 706, "chat_id": 706}
    await manager._do_telegram_recent(job, {"channel": "@demo"}, work_dir)

    assert len(delivery.photos) == 2
    first, second = delivery.photos
    assert "متن پست اول" in first["caption"]
    assert first["keyboard"]["inline_keyboard"][0][0]["url"] == "https://t.me/demo/21"
    assert "تصویر از پست" in second["caption"]
    assert "متن پست اول" not in second["caption"]
    assert second["keyboard"] is None

    texts = [item["text"] for item in delivery.texts]
    assert any("متن پست دوم" in text for text in texts)
    fallback = next(item for item in delivery.texts if "متن پست دوم" in item["text"])
    assert fallback["keyboard"]["inline_keyboard"][0][0]["url"] == "https://t.me/demo/20"
    assert any("فقط متن" in text for text in texts)
    assert any("⚠️" in text for text in texts)
    assert not any("سقف رسانه‌های قابل ارسال" in text for text in texts)


async def test_youtube_search_grid_pages_and_navigation(db, make_config, tmp_path):
    manager, quota, fetcher, delivery = make_manager(db, make_config)
    requested: dict[str, int] = {}

    async def search_videos(query: str, limit: int):
        requested["limit"] = limit
        return [
            {
                "id": f"vid{index:08d}",
                "title": f"Video {index}",
                "url": f"https://www.youtube.com/watch?v=vid{index:08d}",
                "channel": f"Channel {index}",
                "duration": 30 + index,
                "views": index * 1000,
                "thumbnail": f"https://img.example.com/{index}.jpg",
            }
            for index in range(1, 21)
        ]

    manager.youtube.search_videos = search_videos  # type: ignore[method-assign]
    job = {"id": "jyt", "user_id": 560, "chat_id": 560}

    await manager._do_youtube_search(job, {"query": "python"}, tmp_path)
    assert requested["limit"] == 24
    assert len(delivery.photos) == 1
    photo = delivery.photos[0]
    assert photo["photo"][:2] == b"\xff\xd8"
    assert "صفحه 1 از 3" in photo["caption"]
    rows = photo["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows] == [2, 2, 2, 2, 1]
    assert rows[0][0]["text"] == "▶️ 1" and rows[3][1]["text"] == "▶️ 8"
    assert rows[4][0]["text"] == "صفحه بعد ➡️"
    first_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[0][0]["callback_data"].split(":")[1],)
    )
    assert first_choice["kind"] == "yt_video"
    assert json.loads(first_choice["payload"]) == {
        "url": "https://www.youtube.com/watch?v=vid00000001",
        "title": "Video 1",
        "channel": "Channel 1",
    }
    next_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[4][0]["callback_data"].split(":")[1],)
    )
    assert next_choice["kind"] == "yt_search"
    assert json.loads(next_choice["payload"]) == {"query": "python", "page": 2}

    delivery.photos.clear()
    await manager._do_youtube_search(job, {"query": "python", "page": 2}, tmp_path)
    page2 = delivery.photos[-1]
    assert "صفحه 2 از 3" in page2["caption"]
    rows2 = page2["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows2] == [2, 2, 2, 2, 2]
    assert rows2[0][0]["text"] == "▶️ 9" and rows2[3][1]["text"] == "▶️ 16"
    assert [button["text"] for button in rows2[4]] == ["◀️ صفحه قبل", "صفحه بعد ➡️"]
    back_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows2[4][0]["callback_data"].split(":")[1],)
    )
    assert json.loads(back_choice["payload"]) == {"query": "python", "page": 1}
    assert back_choice["kind"] == "yt_search"

    delivery.photos.clear()
    await manager._do_youtube_search(job, {"query": "python", "page": 3}, tmp_path)
    page3 = delivery.photos[-1]
    assert "صفحه 3 از 3" in page3["caption"]
    rows3 = page3["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows3] == [2, 2, 1]
    assert [button["text"] for button in rows3[2]] == ["◀️ صفحه قبل"]

    with pytest.raises(ServiceError, match="صفحه موردنظر"):
        await manager._do_youtube_search(job, {"query": "python", "page": 4}, tmp_path)


async def test_youtube_search_page_job_is_not_search_charged(db, make_config):
    manager, quota, _, _ = make_manager(db, make_config)
    for index, kind in enumerate(
        ("youtube_search_page", "youtube_channel_recent_page", "youtube_channel_search_page")
    ):
        user_id = 561 + index
        job_id, created = await quota.admit_job(
            user_id=user_id,
            chat_id=user_id,
            kind=kind,
            args={"query": "x", "page": 2},
            lane="metadata",
        )
        assert created is True
        assert (await _user(db, user_id))["search_used"] == 0
        row = await db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
        assert row["search_reserved"] == 0 and row["lane"] == "metadata"


async def test_youtube_channel_recent_grid_pages(db, make_config, tmp_path):
    manager, quota, fetcher, delivery = make_manager(db, make_config)
    requested: dict[str, int] = {}

    async def channel_recent(channel: str, limit: int):
        requested["limit"] = limit
        return {
            "channel": "My Channel",
            "url": "https://www.youtube.com/@mychan/videos",
            "videos": [
                {
                    "id": f"vid{index:08d}",
                    "title": f"Video {index}",
                    "url": f"https://www.youtube.com/watch?v=vid{index:08d}",
                    "channel": "My Channel",
                    "duration": 30 + index,
                    "views": index * 1000,
                    "thumbnail": f"https://img.example.com/{index}.jpg",
                }
                for index in range(1, 21)
            ],
        }

    manager.youtube.channel_recent = channel_recent  # type: ignore[method-assign]
    job = {"id": "jcr", "user_id": 580, "chat_id": 580}

    await manager._do_youtube_channel_recent(job, {"channel": "@mychan"}, tmp_path)
    assert requested["limit"] == 24
    assert len(delivery.photos) == 1
    photo = delivery.photos[0]
    assert photo["photo"][:2] == b"\xff\xd8"
    assert "My Channel" in photo["caption"] and "صفحه 1 از 3" in photo["caption"]
    rows = photo["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows] == [2, 2, 2, 2, 1]
    assert rows[0][0]["text"] == "▶️ 1" and rows[3][1]["text"] == "▶️ 8"
    assert rows[4][0]["text"] == "صفحه بعد ➡️"
    next_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[4][0]["callback_data"].split(":")[1],)
    )
    assert next_choice["kind"] == "yt_channel"
    assert json.loads(next_choice["payload"]) == {
        "url": "https://www.youtube.com/@mychan/videos",
        "page": 2,
    }
    first_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[0][0]["callback_data"].split(":")[1],)
    )
    assert first_choice["kind"] == "yt_video"

    delivery.photos.clear()
    await manager._do_youtube_channel_recent_page(
        job, {"channel": "https://www.youtube.com/@mychan/videos", "page": 2}, tmp_path
    )
    page2 = delivery.photos[-1]
    assert "صفحه 2 از 3" in page2["caption"]
    rows2 = page2["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows2] == [2, 2, 2, 2, 2]
    assert rows2[0][0]["text"] == "▶️ 9" and rows2[3][1]["text"] == "▶️ 16"
    assert [button["text"] for button in rows2[4]] == ["◀️ صفحه قبل", "صفحه بعد ➡️"]
    back_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows2[4][0]["callback_data"].split(":")[1],)
    )
    assert back_choice["kind"] == "yt_channel"
    assert json.loads(back_choice["payload"]) == {
        "url": "https://www.youtube.com/@mychan/videos",
        "page": 1,
    }

    delivery.photos.clear()
    await manager._do_youtube_channel_recent(job, {"channel": "@mychan", "page": 3}, tmp_path)
    page3 = delivery.photos[-1]
    assert "صفحه 3 از 3" in page3["caption"]
    rows3 = page3["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows3] == [2, 2, 1]
    assert [button["text"] for button in rows3[2]] == ["◀️ صفحه قبل"]

    with pytest.raises(ServiceError, match="صفحه موردنظر"):
        await manager._do_youtube_channel_recent(job, {"channel": "@mychan", "page": 4}, tmp_path)


async def test_youtube_channel_search_grid_pages(db, make_config, tmp_path):
    manager, quota, fetcher, delivery = make_manager(db, make_config)
    requested: dict[str, int] = {}

    async def search_channels(query: str, limit: int):
        requested["limit"] = limit
        return [
            {
                "id": f"UC{index:023d}",
                "title": f"Channel {index}",
                "url": f"https://www.youtube.com/channel/UC{index:023d}/videos",
                "subscribers": f"{index}K subscribers",
                "videos": f"{index * 10} videos",
                "description": f"About {index}",
                "thumbnail": f"https://yt3.example.com/{index}.jpg",
            }
            for index in range(1, 21)
        ]

    manager.youtube.search_channels = search_channels  # type: ignore[method-assign]
    job = {"id": "jcs", "user_id": 581, "chat_id": 581}

    await manager._do_youtube_channel_search(job, {"query": "tech"}, tmp_path)
    assert requested["limit"] == 24
    assert len(delivery.photos) == 1
    photo = delivery.photos[0]
    assert photo["photo"][:2] == b"\xff\xd8"
    assert "tech" in photo["caption"] and "صفحه 1 از 3" in photo["caption"]
    rows = photo["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows] == [2, 2, 2, 2, 1]
    assert rows[0][0]["text"] == "📺 1" and rows[3][1]["text"] == "📺 8"
    assert rows[4][0]["text"] == "صفحه بعد ➡️"
    first_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[0][0]["callback_data"].split(":")[1],)
    )
    assert first_choice["kind"] == "yt_channel"
    assert json.loads(first_choice["payload"]) == {
        "url": "https://www.youtube.com/channel/UC00000000000000000000001/videos",
        "title": "Channel 1",
    }
    next_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[4][0]["callback_data"].split(":")[1],)
    )
    assert next_choice["kind"] == "yt_channel_search"
    assert json.loads(next_choice["payload"]) == {"query": "tech", "page": 2}

    delivery.photos.clear()
    await manager._do_youtube_channel_search_page(job, {"query": "tech", "page": 2}, tmp_path)
    page2 = delivery.photos[-1]
    assert "صفحه 2 از 3" in page2["caption"]
    rows2 = page2["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows2] == [2, 2, 2, 2, 2]
    assert rows2[0][0]["text"] == "📺 9" and rows2[3][1]["text"] == "📺 16"
    assert [button["text"] for button in rows2[4]] == ["◀️ صفحه قبل", "صفحه بعد ➡️"]
    back_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows2[4][0]["callback_data"].split(":")[1],)
    )
    assert back_choice["kind"] == "yt_channel_search"
    assert json.loads(back_choice["payload"]) == {"query": "tech", "page": 1}

    delivery.photos.clear()
    await manager._do_youtube_channel_search(job, {"query": "tech", "page": 3}, tmp_path)
    page3 = delivery.photos[-1]
    assert "صفحه 3 از 3" in page3["caption"]
    rows3 = page3["keyboard"]["inline_keyboard"]
    assert [len(row) for row in rows3] == [2, 2, 1]
    assert [button["text"] for button in rows3[2]] == ["◀️ صفحه قبل"]

    with pytest.raises(ServiceError, match="صفحه موردنظر"):
        await manager._do_youtube_channel_search(job, {"query": "tech", "page": 4}, tmp_path)


async def test_github_releases_compact_list_and_detail(db, make_config):
    manager, quota, _, delivery = make_manager(db, make_config)
    releases = [
        {
            "tag": "v2.0",
            "name": "Version Two",
            "prerelease": False,
            "published_at": "2026-01-02T03:04:05Z",
            "body": "Release notes here",
            "assets": [
                {
                    "id": 1,
                    "name": "app.zip",
                    "size": 2048,
                    "download_url": "https://github.com/o/r/releases/download/v2.0/app.zip",
                    "content_type": "application/zip",
                },
                {
                    "id": 2,
                    "name": "huge.bin",
                    "size": 999_999_999_999,
                    "download_url": "https://github.com/o/r/releases/download/v2.0/huge.bin",
                    "content_type": "",
                },
            ],
        },
        {
            "tag": "v1.0",
            "name": "v1.0",
            "prerelease": True,
            "published_at": "2025-12-01T00:00:00Z",
            "body": "",
            "assets": [],
        },
    ]
    limits: list[int] = []

    async def list_releases(repo: str, limit: int = 6):
        limits.append(limit)
        return releases

    manager.github.list_releases = list_releases  # type: ignore[method-assign]
    job = {"id": "jgh", "user_id": 562, "chat_id": 562}

    await manager._do_github_releases(job, {"repo": "o/r"}, Path("."))
    assert len(delivery.texts) == 1
    compact = delivery.texts[0]
    assert "نسخه‌های مخزن o/r" in compact["text"]
    rows = compact["keyboard"]["inline_keyboard"]
    labels = [row[0]["text"] for row in rows]
    assert labels[0] == "🏷 v2.0 • 2 فایل"
    assert labels[1] == "🏷 v1.0 (پیش‌انتشار) • 0 فایل"
    assert labels[2].startswith("⬅️ بازگشت به مخزن")
    first = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[0][0]["callback_data"].split(":")[1],)
    )
    assert first["kind"] == "gh_release"
    assert json.loads(first["payload"]) == {"repo": "o/r", "tag": "v2.0"}
    back = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (rows[2][0]["callback_data"].split(":")[1],)
    )
    assert back["kind"] == "gh_repo"
    assert json.loads(back["payload"]) == {"repo": "o/r"}

    await manager._do_github_release(job, {"repo": "o/r", "tag": "v2.0"}, Path("."))
    assert len(delivery.texts) == 2
    detail = delivery.texts[1]
    assert "v2.0" in detail["text"] and "Release notes here" in detail["text"]
    detail_rows = detail["keyboard"]["inline_keyboard"]
    asset_choice = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (detail_rows[0][0]["callback_data"].split(":")[1],)
    )
    assert asset_choice["kind"] == "gh_asset"
    assert json.loads(asset_choice["payload"]) == {"repo": "o/r", "tag": "v2.0", "name": "app.zip"}
    assert detail_rows[1][0]["callback_data"] == "noop"
    assert "بزرگ‌تر از سقف" in detail_rows[1][0]["text"]
    other = await db.fetchone(
        "SELECT * FROM choices WHERE id=?", (detail_rows[2][0]["callback_data"].split(":")[1],)
    )
    assert other["kind"] == "gh_repo"
    assert detail_rows[3][0]["url"] == "https://github.com/o/r/releases/tag/v2.0"

    with pytest.raises(ServiceError, match="نسخه موردنظر"):
        await manager._do_github_release(job, {"repo": "o/r", "tag": "v9.9"}, Path("."))
    assert limits[:2] == [6, 10]
