from __future__ import annotations

import asyncio
import logging
from typing import Any

from .api import BaleAPI, BaleError
from .delivery import Delivery, DeliveryError
from .storage import Database
from .util import esc, iso

log = logging.getLogger("bale_bot.broadcasts")
BATCH_SIZE = 10
SEND_GAP = 0.08


class BroadcastService:
    def __init__(self, db: Database, api: BaleAPI, delivery: Delivery) -> None:
        self.db = db
        self.api = api
        self.delivery = delivery
        self._stopping = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._stopping = False
        self._task = asyncio.create_task(self._worker(), name="broadcast-worker")

    def notify(self) -> None:
        self._wake.set()

    async def stop(self, grace: float = 15.0) -> None:
        self._stopping = True
        self._wake.set()
        if self._task is None:
            return
        done, pending = await asyncio.wait([self._task], timeout=grace)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._task = None

    async def create(
        self,
        created_by: int,
        *,
        content_type: str,
        text: str,
        media_file_id: str | None,
        audience: str,
    ) -> tuple[int, int]:
        if content_type not in {"text", "photo", "video"}:
            raise ValueError("invalid content type")
        if audience not in {"all", "free", "premium"}:
            raise ValueError("invalid audience")
        now = iso()
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "INSERT INTO broadcasts(created_by, content_type, text, media_file_id, audience, status, cursor_id, "
                "created_at, updated_at) VALUES(?, ?, ?, ?, ?, 'queued', 0, ?, ?)",
                (created_by, content_type, text, media_file_id, audience, now, now),
            )
            broadcast_id = int(cursor.lastrowid or 0)
            await cursor.close()
            if audience == "all":
                where = "banned_at IS NULL"
                params: tuple[Any, ...] = ()
            elif audience == "premium":
                where = "banned_at IS NULL AND premium_until IS NOT NULL AND premium_until > ?"
                params = (now,)
            else:
                where = "banned_at IS NULL AND (premium_until IS NULL OR premium_until <= ?)"
                params = (now,)
            cursor = await conn.execute(f"SELECT id FROM users WHERE {where}", params)
            user_ids = [int(row["id"]) for row in await cursor.fetchall()]
            await cursor.close()
            if user_ids:
                await conn.executemany(
                    "INSERT OR IGNORE INTO broadcast_recipients(broadcast_id, user_id, status) VALUES(?, ?, 'pending')",
                    [(broadcast_id, uid) for uid in user_ids],
                )
            else:
                await conn.execute(
                    "UPDATE broadcasts SET status='done', updated_at=? WHERE id=?", (now, broadcast_id)
                )
        self.notify()
        return broadcast_id, len(user_ids)

    async def set_status(self, broadcast_id: int, action: str) -> str:
        now = iso()
        async with self.db.tx() as conn:
            cursor = await conn.execute("SELECT * FROM broadcasts WHERE id=?", (broadcast_id,))
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return "ارسال پیدا نشد."
            status = str(row["status"])
            if action == "pause":
                if status in {"queued", "running"}:
                    await conn.execute("UPDATE broadcasts SET status='paused', updated_at=? WHERE id=?", (now, broadcast_id))
                    return "ارسال موقتاً متوقف شد."
                return f"ارسال در وضعیت «{status}» قابل توقف نیست."
            if action == "resume":
                if status == "paused":
                    await conn.execute("UPDATE broadcasts SET status='running', updated_at=? WHERE id=?", (now, broadcast_id))
                    self.notify()
                    return "ارسال از سر گرفته شد."
                return f"ارسال در وضعیت «{status}» قابل ادامه نیست."
            if action == "cancel":
                if status in {"queued", "running", "paused"}:
                    await conn.execute("UPDATE broadcasts SET status='cancelled', updated_at=? WHERE id=?", (now, broadcast_id))
                    return "ارسال لغو شد."
                return f"ارسال در وضعیت «{status}» قابل لغو نیست."
            return "عملیات نامعتبر است."

    async def counts(self, broadcast_id: int) -> dict[str, int]:
        rows = await self.db.fetchall(
            "SELECT status, COUNT(*) AS n FROM broadcast_recipients WHERE broadcast_id=? GROUP BY status",
            (broadcast_id,),
        )
        result = {"pending": 0, "sent": 0, "failed": 0, "skipped": 0}
        for row in rows:
            if row["status"] in result:
                result[row["status"]] = int(row["n"])
        return result

    async def _worker(self) -> None:
        while not self._stopping:
            try:
                row = await self.db.fetchone(
                    "SELECT * FROM broadcasts WHERE status IN ('queued','running') ORDER BY id LIMIT 1"
                )
            except Exception:  # pragma: no cover
                log.exception("broadcast poll failed")
                row = None
            if row is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=4.0)
                except TimeoutError:
                    pass
                continue
            try:
                await self._process(int(row["id"]))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("broadcast %s crashed; will retry", row["id"])
                await asyncio.sleep(3)

    async def _process(self, broadcast_id: int) -> None:
        await self.db.execute(
            "UPDATE broadcasts SET status='running', updated_at=? WHERE id=? AND status='queued'",
            (iso(), broadcast_id),
        )
        while not self._stopping:
            broadcast = await self.db.fetchone("SELECT * FROM broadcasts WHERE id=?", (broadcast_id,))
            if broadcast is None or broadcast["status"] != "running":
                return
            cursor_id = int(broadcast["cursor_id"] or 0)
            recipients = await self.db.fetchall(
                "SELECT r.user_id, u.banned_at FROM broadcast_recipients r "
                "LEFT JOIN users u ON u.id=r.user_id "
                "WHERE r.broadcast_id=? AND r.status='pending' AND r.user_id>? ORDER BY r.user_id LIMIT ?",
                (broadcast_id, cursor_id, BATCH_SIZE),
            )
            if not recipients:
                await self.db.execute(
                    "UPDATE broadcasts SET status='done', updated_at=? WHERE id=? AND status='running'",
                    (iso(), broadcast_id),
                )
                return
            last_id = cursor_id
            for recipient in recipients:
                if self._stopping:
                    break
                user_id = int(recipient["user_id"])
                last_id = user_id
                if recipient["banned_at"] is not None or user_id == int(broadcast["created_by"]):
                    # Skip banned users silently (marked sent=skipped) and the author.
                    await self.db.execute(
                        "UPDATE broadcast_recipients SET status='skipped', error='skipped', sent_at=? "
                        "WHERE broadcast_id=? AND user_id=?",
                        (iso(), broadcast_id, user_id),
                    )
                    continue
                error = await self._send_one(user_id, broadcast)
                if error is None:
                    await self.db.execute(
                        "UPDATE broadcast_recipients SET status='sent', error=NULL, sent_at=? "
                        "WHERE broadcast_id=? AND user_id=?",
                        (iso(), broadcast_id, user_id),
                    )
                else:
                    await self.db.execute(
                        "UPDATE broadcast_recipients SET status='failed', error=? WHERE broadcast_id=? AND user_id=?",
                        (error[:200], broadcast_id, user_id),
                    )
                await asyncio.sleep(SEND_GAP)
            await self.db.execute(
                "UPDATE broadcasts SET cursor_id=?, updated_at=? WHERE id=?",
                (last_id, iso(), broadcast_id),
            )
            # Check pause/cancel between batches.
            row = await self.db.fetchone("SELECT status FROM broadcasts WHERE id=?", (broadcast_id,))
            if row is None or row["status"] != "running":
                return

    async def _send_one(self, user_id: int, broadcast: dict[str, Any]) -> str | None:
        content_type = str(broadcast["content_type"])
        text = str(broadcast.get("text") or "")
        file_id = broadcast.get("media_file_id")
        for attempt in range(2):
            try:
                if content_type == "photo" and file_id:
                    await self.api.send_cached_photo(
                        user_id, str(file_id), caption=text[:1024] if text else None
                    )
                elif content_type == "video" and file_id:
                    await self.api.send_cached_video(
                        user_id, str(file_id), caption=text[:1024] if text else None
                    )
                else:
                    await self.delivery.send_text(user_id, esc(text, 3500) or "…")
                return None
            except DeliveryError as exc:
                if exc.retryable and attempt == 0:
                    await asyncio.sleep(2)
                    continue
                return exc.message
            except BaleError as exc:
                if exc.retryable and attempt == 0:
                    await asyncio.sleep(2)
                    continue
                return exc.description or "delivery failed"
            except Exception as exc:  # noqa: BLE001
                return str(exc)
        return "delivery failed"
