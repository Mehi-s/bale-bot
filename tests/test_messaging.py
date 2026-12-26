from __future__ import annotations

import asyncio
import time

from bale_bot.ads import AD_LABEL, AdService
from bale_bot.api import BaleError
from bale_bot.broadcasts import BroadcastService
from bale_bot.util import iso


class MessagingAPI:
    def __init__(self) -> None:
        self.cached_photos: list[dict] = []
        self.cached_videos: list[dict] = []
        self.fail_cached_photo = False

    async def send_cached_photo(self, chat_id: int, file_id: str, **kwargs):
        if self.fail_cached_photo:
            raise BaleError(400, "wrong file identifier")
        self.cached_photos.append({"chat_id": chat_id, "file_id": file_id, **kwargs})
        return {"message_id": 1}

    async def send_cached_video(self, chat_id: int, file_id: str, **kwargs):
        self.cached_videos.append({"chat_id": chat_id, "file_id": file_id, **kwargs})
        return {"message_id": 2}


class MessagingDelivery:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.fail_text: Exception | None = None

    async def send_text(self, chat_id: int, text: str, keyboard=None) -> None:
        if self.fail_text is not None:
            raise self.fail_text
        self.sent.append({"chat_id": chat_id, "text": text, "keyboard": keyboard})


async def _seed_users(db, users: list[tuple[int, str | None]]) -> None:
    now = iso()
    async with db.tx() as conn:
        await conn.executemany(
            "INSERT INTO users(id, created_at, last_seen_at, banned_at) VALUES(?, ?, ?, ?)",
            [(uid, now, now, banned) for uid, banned in users],
        )


async def _wait_broadcast(db, broadcast_id: int, statuses: set[str], timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    row = None
    while time.monotonic() < deadline:
        row = await db.fetchone("SELECT * FROM broadcasts WHERE id=?", (broadcast_id,))
        if row is not None and row["status"] in statuses:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"broadcast {broadcast_id} did not reach {statuses}; last={row}")


async def test_broadcast_worker_sends_skips_banned_and_author(db):
    api = MessagingAPI()
    delivery = MessagingDelivery()
    service = BroadcastService(db, api, delivery)  # type: ignore[arg-type]
    await _seed_users(db, [(1, None), (2, None), (3, None)])

    broadcast_id, total = await service.create(
        created_by=3, content_type="text", text="Hello <all>", media_file_id=None, audience="all"
    )
    assert total == 3
    await db.execute("UPDATE users SET banned_at=? WHERE id=2", (iso(),))

    await service.start()
    try:
        row = await _wait_broadcast(db, broadcast_id, {"done", "cancelled", "paused"})
    finally:
        await service.stop(grace=1.0)

    assert row["status"] == "done"
    assert [item["chat_id"] for item in delivery.sent] == [1]
    assert delivery.sent[0]["text"] == "Hello &lt;all&gt;"
    counts = await service.counts(broadcast_id)
    assert counts == {"pending": 0, "sent": 1, "failed": 0, "skipped": 2}


async def test_broadcast_pause_blocks_worker_and_resume_completes(db):
    api = MessagingAPI()
    delivery = MessagingDelivery()
    service = BroadcastService(db, api, delivery)  # type: ignore[arg-type]
    await _seed_users(db, [(11, None), (12, None)])
    broadcast_id, total = await service.create(
        created_by=900001, content_type="text", text="Paused", media_file_id=None, audience="all"
    )
    assert total == 2

    assert "موقتاً متوقف" in await service.set_status(broadcast_id, "pause")
    await service.start()
    try:
        await asyncio.sleep(0.2)
        row = await db.fetchone("SELECT * FROM broadcasts WHERE id=?", (broadcast_id,))
        assert row["status"] == "paused"
        assert delivery.sent == []

        assert "از سر گرفته" in await service.set_status(broadcast_id, "resume")
        row = await _wait_broadcast(db, broadcast_id, {"done"})
    finally:
        await service.stop(grace=1.0)
    assert row["status"] == "done"
    assert sorted(item["chat_id"] for item in delivery.sent) == [11, 12]

    assert "قابل لغو نیست" in await service.set_status(broadcast_id, "cancel")
    assert "پیدا نشد" in await service.set_status(999, "pause")
    assert await service.set_status(broadcast_id, "bogus") == "عملیات نامعتبر است."


async def test_broadcast_cancel_while_paused(db):
    service = BroadcastService(db, MessagingAPI(), MessagingDelivery())  # type: ignore[arg-type]
    await _seed_users(db, [(21, None)])
    broadcast_id, _ = await service.create(
        created_by=900001, content_type="text", text="Cancel me", media_file_id=None, audience="all"
    )
    assert "متوقف" in await service.set_status(broadcast_id, "pause")
    assert "لغو شد" in await service.set_status(broadcast_id, "cancel")
    row = await db.fetchone("SELECT status FROM broadcasts WHERE id=?", (broadcast_id,))
    assert row["status"] == "cancelled"
    assert "قابل ادامه نیست" in await service.set_status(broadcast_id, "resume")


async def test_ads_global_cap_frequency_audience_and_fallback(db):
    api = MessagingAPI()
    delivery = MessagingDelivery()
    service = AdService(db, api, delivery)  # type: ignore[arg-type]
    now = iso()
    await _seed_users(db, [(31, None), (32, None), (33, None)])
    await db.execute("UPDATE users SET premium_until='2099-01-01T00:00:00Z' WHERE id=32")
    async with db.tx() as conn:
        await conn.execute(
            "INSERT INTO ads(created_by, content_type, text, button_text, button_url, audience, active, "
            "frequency_per_day, created_at) VALUES(1, 'text', 'Ad all', 'بیشتر', 'https://example.com', 'all', 1, 1, ?)",
            (now,),
        )
        await conn.execute(
            "INSERT INTO ads(created_by, content_type, text, audience, active, frequency_per_day, created_at) "
            "VALUES(1, 'text', 'Ad free', 'free', 1, 5, ?)",
            (now,),
        )
        await conn.execute(
            "INSERT INTO ads(created_by, content_type, text, media_file_id, audience, active, frequency_per_day, "
            "created_at) VALUES(1, 'photo', 'Ad photo', 'file-1', 'premium', 1, 1, ?)",
            (now,),
        )
    await db.set_setting("ads_frequency_per_day", 2)

    assert await service.maybe_send(31, 31) is True
    assert delivery.sent[-1]["text"].startswith(AD_LABEL)
    assert "Ad all" in delivery.sent[-1]["text"]
    assert delivery.sent[-1]["keyboard"]["inline_keyboard"][0][0]["url"] == "https://example.com"
    assert await service.maybe_send(31, 31) is True
    assert "Ad free" in delivery.sent[-1]["text"]
    assert delivery.sent[-1]["keyboard"] is None
    assert await service.maybe_send(31, 31) is False

    api.fail_cached_photo = True
    assert await service.maybe_send(32, 32) is True
    assert api.cached_photos == []
    assert "Ad photo" in delivery.sent[-1]["text"]
    assert delivery.sent[-1]["chat_id"] == 32
    assert await service.maybe_send(32, 32) is True
    assert "Ad all" in delivery.sent[-1]["text"]
    assert await service.maybe_send(32, 32) is False

    await db.execute("UPDATE users SET banned_at=? WHERE id=33", (iso(),))
    assert await service.maybe_send(33, 33) is False
    assert await service.maybe_send(999, 999) is False

    await db.set_setting("ads_enabled", False)
    assert await service.maybe_send(31, 31) is False
    stats = await service.stats()
    assert stats["total"] == 3
    assert stats["impressions"] == 4
