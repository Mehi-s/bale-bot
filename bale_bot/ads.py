from __future__ import annotations

import logging
from typing import Any

from .api import BaleAPI, BaleError
from .delivery import Delivery, DeliveryError
from .quota import is_premium_row
from .storage import Database
from .util import esc, iso, safe_url, tehran_day

log = logging.getLogger("bale_bot.ads")
AD_LABEL = "📢 <i>پیام تبلیغاتی</i>"


class AdService:
    def __init__(self, db: Database, api: BaleAPI, delivery: Delivery) -> None:
        self.db = db
        self.api = api
        self.delivery = delivery

    async def maybe_send(self, user_id: int, chat_id: int) -> bool:
        if not await self.db.get_bool("ads_enabled", True):
            return False
        if await self.db.get_bool("maintenance", False):
            return False
        user = await self.db.get_user(user_id)
        if user is None or user.get("banned_at"):
            return False
        premium = is_premium_row(user)
        audience = "premium" if premium else "free"
        now = iso()
        ads = await self.db.fetchall(
            "SELECT * FROM ads WHERE active=1 AND archived=0 "
            "AND (starts_at IS NULL OR starts_at='' OR starts_at<=?) "
            "AND (ends_at IS NULL OR ends_at='' OR ends_at>=?) "
            "AND audience IN ('all', ?) ORDER BY impressions ASC, id ASC LIMIT 8",
            (now, now, audience),
        )
        if not ads:
            return False
        global_cap = max(0, await self.db.get_int("ads_frequency_per_day", 2))
        if global_cap <= 0:
            return False
        today = tehran_day()
        row = await self.db.fetchone(
            "SELECT COALESCE(SUM(seen), 0) AS n FROM ad_deliveries WHERE user_id=? AND day=?", (user_id, today)
        )
        if row and int(row["n"]) >= global_cap:
            return False
        for ad in ads:
            seen_row = await self.db.fetchone(
                "SELECT seen FROM ad_deliveries WHERE ad_id=? AND user_id=? AND day=?",
                (int(ad["id"]), user_id, today),
            )
            seen = int(seen_row["seen"]) if seen_row else 0
            if seen >= max(1, int(ad["frequency_per_day"])):
                continue
            try:
                await self._send(chat_id, ad)
            except (DeliveryError, BaleError) as exc:
                log.warning("ad %s delivery failed for %s: %s", ad["id"], user_id, exc)
                continue
            await self.db.execute(
                "INSERT INTO ad_deliveries(ad_id, user_id, day, seen) VALUES(?, ?, ?, 1) "
                "ON CONFLICT(ad_id, user_id, day) DO UPDATE SET seen=seen+1",
                (int(ad["id"]), user_id, today),
            )
            await self.db.execute("UPDATE ads SET impressions=impressions+1 WHERE id=?", (int(ad["id"]),))
            return True
        return False

    def _keyboard(self, ad: dict[str, Any]) -> dict[str, Any] | None:
        text = " ".join(str(ad.get("button_text") or "").split())[:60]
        url = safe_url(ad.get("button_url"))
        if not text or not url:
            return None
        return {"inline_keyboard": [[{"text": text, "url": url}]]}

    async def _send(self, chat_id: int, ad: dict[str, Any]) -> None:
        keyboard = self._keyboard(ad)
        text = str(ad.get("text") or "").strip()
        content_type = str(ad.get("content_type") or "text")
        try:
            if content_type == "photo" and ad.get("media_file_id"):
                caption = (AD_LABEL + "\n\n" + esc(text, 850))[:1024]
                await self.api.send_cached_photo(chat_id, str(ad["media_file_id"]), caption=caption, reply_markup=keyboard)
            elif content_type == "video" and ad.get("media_file_id"):
                caption = (AD_LABEL + "\n\n" + esc(text, 850))[:1024]
                await self.api.send_cached_video(chat_id, str(ad["media_file_id"]), caption=caption, reply_markup=keyboard)
            else:
                await self.delivery.send_text(chat_id, AD_LABEL + "\n\n" + esc(text, 3000), keyboard)
        except BaleError as exc:
            if content_type in {"photo", "video"} and exc.code == 400:
                # Media reference rejected by Bale: still deliver the paid text instead of dropping the ad.
                await self.delivery.send_text(chat_id, AD_LABEL + "\n\n" + esc(text, 3000) or AD_LABEL, keyboard)
                return
            raise DeliveryError("ارسال پیام تبلیغاتی ناموفق بود.", retryable=bool(exc.retryable)) from exc

    async def stats(self) -> dict[str, Any]:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS total, COALESCE(SUM(active=1 AND archived=0), 0) AS active, "
            "COALESCE(SUM(impressions), 0) AS impressions FROM ads"
        )
        return dict(row) if row else {"total": 0, "active": 0, "impressions": 0}
