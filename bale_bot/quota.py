from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta
from typing import Any

from .storage import Database, StorageError
from .util import TEHRAN, iso, normalize_code, now_utc, parse_iso, tehran_day

MB = 1024 * 1024
DOWNLOAD_KINDS = {"youtube_download", "github_zip", "github_asset", "url_file", "telegram_recent"}
SEARCH_KINDS = {"youtube_search", "youtube_channel_search", "youtube_channel_recent", "web_search", "github_search"}


class QuotaError(Exception):
    def __init__(self, message: str, *, code: str = "quota") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def is_premium_row(user: dict[str, Any], now: datetime | None = None) -> bool:
    expires = parse_iso(user.get("premium_until"))
    return bool(expires and expires > (now or now_utc()))


def tehran_day_start(now: datetime | None = None) -> str:
    local = (now or now_utc()).astimezone(TEHRAN)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return iso(start)


class QuotaService:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def premium_active(self, user_id: int) -> bool:
        user = await self.db.get_user(user_id)
        return bool(user and is_premium_row(user))

    async def daily_used(self, user_id: int, *, now: datetime | None = None) -> int:
        row = await self.db.fetchone(
            "SELECT COALESCE(SUM(-delta_bytes), 0) AS used FROM quota_events "
            "WHERE user_id=? AND created_at>=? AND kind IN ('download_premium','refund_premium')",
            (user_id, tehran_day_start(now)),
        )
        return max(0, int(row["used"])) if row else 0

    async def status(self, user_id: int, *, now: datetime | None = None) -> dict[str, Any]:
        now = now or now_utc()
        user = await self.db.get_user(user_id)
        if user is None:
            user = await self.db.ensure_user(user_id)
        premium = is_premium_row(user, now)
        free_limit = await self.db.get_int("free_search_limit", 5)
        today = tehran_day(now)
        search_used = int(user.get("search_used") or 0) if user.get("search_day") == today else 0
        daily_mb = int(user.get("premium_daily_mb") or 2000)
        used = await self.daily_used(user_id, now=now)
        remaining = max(0, daily_mb * MB - used) if premium else max(0, int(user.get("traffic_bytes") or 0))
        free_download_enabled = await self.db.get_bool("free_download_enabled", False)
        return {
            "user_id": user_id,
            "premium": premium,
            "premium_until": user.get("premium_until"),
            "premium_daily_mb": daily_mb,
            "premium_daily_used": used if premium else 0,
            "search_used": search_used,
            "search_limit": free_limit,
            "search_left": None if premium else max(0, free_limit - search_used),
            "traffic_bytes": int(user.get("traffic_bytes") or 0),
            "remaining_bytes": remaining,
            "download_allowed": premium or free_download_enabled,
            "banned": bool(user.get("banned_at")),
        }

    async def admit_job(
        self,
        *,
        user_id: int,
        chat_id: int,
        kind: str,
        args: dict[str, Any],
        lane: str,
        source_update_id: int | None = None,
    ) -> tuple[str, bool]:
        """Atomically check quotas/limits and insert a durable job.

        Returns (job_id, created). Existing job for the same source update is reused.
        """
        now_dt = now_utc()
        now = now_dt.timestamp()
        today = tehran_day(now_dt)
        day_start = tehran_day_start(now_dt)
        free_limit = await self.db.get_int("free_search_limit", 5)
        queue_max = await self.db.get_int("queue_max", 25)
        per_user_active = await self.db.get_int("active_jobs_per_user", 2)
        hourly_limit = await self.db.get_int("hourly_jobs_limit", 30)
        max_attempts = await self.db.get_int("job_attempts", 2)
        free_download_enabled = await self.db.get_bool("free_download_enabled", False)
        free_bytes = await self.db.get_int("free_traffic_mb", 60) * MB
        maintenance = await self.db.get_bool("maintenance", False)
        wants_search = kind in SEARCH_KINDS
        wants_download = kind in DOWNLOAD_KINDS
        owners = await self._owners()

        async with self.db.tx() as conn:
            if source_update_id is not None:
                cursor = await conn.execute("SELECT id FROM jobs WHERE source_update_id=?", (source_update_id,))
                existing = await cursor.fetchone()
                await cursor.close()
                if existing is not None:
                    return str(existing["id"]), False
            if maintenance and user_id not in owners:
                raise QuotaError("ربات موقتاً در حال تعمیر و نگهداری است. کمی بعد دوباره تلاش کنید.", code="maintenance")
            await conn.execute(
                "INSERT OR IGNORE INTO users(id, traffic_bytes, created_at, last_seen_at) VALUES(?, ?, ?, ?)",
                (user_id, free_bytes, iso(now_dt), iso(now_dt)),
            )
            cursor = await conn.execute("SELECT * FROM users WHERE id=?", (user_id,))
            user = await cursor.fetchone()
            await cursor.close()
            if user is None:
                raise StorageError("user row missing")
            if user["banned_at"]:
                raise QuotaError("دسترسی حساب شما مسدود شده است. برای پیگیری از بخش پشتیبانی پیام بدهید.", code="banned")
            premium = is_premium_row(dict(user), now_dt)

            if wants_search and not premium:
                used = int(user["search_used"] or 0) if user["search_day"] == today else 0
                if used >= free_limit:
                    raise QuotaError(
                        "سهم جستجوی رایگان امروز شما تمام شده است. با تهیه اشتراک پریمیوم جستجوی نامحدود داشته باشید.",
                        code="search_limit",
                    )
                await conn.execute(
                    "UPDATE users SET search_used=?, search_day=? WHERE id=?",
                    (used + 1, today, user_id),
                )

            if wants_download:
                if not premium and not free_download_enabled:
                    raise QuotaError(
                        "دانلود فایل و ویدیو ویژه کاربران پریمیوم است. با تهیه اشتراک از منوی «خرید اشتراک» فعالش کنید.",
                        code="premium_required",
                    )
                if premium:
                    cursor = await conn.execute(
                        "SELECT COALESCE(SUM(-delta_bytes), 0) AS used FROM quota_events "
                        "WHERE user_id=? AND created_at>=? AND kind IN ('download_premium','refund_premium')",
                        (user_id, day_start),
                    )
                    row = await cursor.fetchone()
                    await cursor.close()
                    used_bytes = max(0, int(row["used"])) if row else 0
                    remaining = max(0, int(user["premium_daily_mb"] or 2000) * MB - used_bytes)
                else:
                    remaining = max(0, int(user["traffic_bytes"] or 0))
                if remaining <= 0:
                    raise QuotaError(
                        "سهم ترافیک شما تمام شده است. فردا سهم پریمیوم شما تمدید می‌شود یا می‌توانید اشتراک تهیه کنید.",
                        code="traffic_limit",
                    )

            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued','running') AND user_id=?",
                (user_id,),
            )
            active = int((await cursor.fetchone())["n"])
            await cursor.close()
            if active >= per_user_active:
                raise QuotaError("شما هم‌زمان چند درخواست فعال دارید. تا پایان آن‌ها صبر کنید.", code="active_limit")
            cursor = await conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE status='queued'")
            queued = int((await cursor.fetchone())["n"])
            await cursor.close()
            if queued >= queue_max:
                raise QuotaError("صف پردازش در حال حاضر پر است. کمی بعد دوباره تلاش کنید.", code="queue_full")
            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE user_id=? AND created_at>=?",
                (user_id, now - 3600),
            )
            hourly = int((await cursor.fetchone())["n"])
            await cursor.close()
            if hourly >= hourly_limit:
                raise QuotaError("تعداد درخواست‌های ساعتی شما به سقف مجاز رسیده است. کمی بعد دوباره تلاش کنید.", code="hourly_limit")

            job_id = secrets.token_hex(8)
            await conn.execute(
                "INSERT INTO jobs(id, user_id, chat_id, kind, args, lane, status, priority, created_at, "
                "attempts, max_attempts, source_update_id, search_reserved, phase, quota_state) "
                "VALUES(?, ?, ?, ?, ?, ?, 'queued', 0, ?, 0, ?, ?, ?, 'queued', 'active')",
                (
                    job_id,
                    user_id,
                    chat_id,
                    kind,
                    json.dumps(args, ensure_ascii=False, separators=(",", ":")),
                    lane,
                    now,
                    max_attempts,
                    source_update_id,
                    1 if wants_search else 0,
                ),
            )
            await conn.execute(
                "UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'"
            )
        return job_id, True

    async def _owners(self) -> set[int]:
        rows = await self.db.fetchall("SELECT user_id FROM admin_members WHERE role='owner'")
        return {int(row["user_id"]) for row in rows}

    async def charge_download(self, *, user_id: int, job_id: str, size: int) -> int:
        """Charge actual delivered bytes atomically; returns remaining bytes."""
        if size <= 0:
            raise StorageError("charge size must be positive")
        now_dt = now_utc()
        day_start = tehran_day_start(now_dt)
        free_download_enabled = await self.db.get_bool("free_download_enabled", False)
        async with self.db.tx() as conn:
            cursor = await conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,))
            job = await cursor.fetchone()
            await cursor.close()
            if job is None or job["user_id"] != user_id:
                raise QuotaError("درخواست پیدا نشد.")
            if job["quota_state"] == "settled":
                cursor = await conn.execute("SELECT * FROM users WHERE id=?", (user_id,))
                user = await cursor.fetchone()
                await cursor.close()
                if user is None:
                    raise QuotaError("حساب کاربری پیدا نشد.")
                premium = is_premium_row(dict(user), now_dt)
                cursor = await conn.execute(
                    "SELECT COALESCE(SUM(-delta_bytes), 0) AS used FROM quota_events "
                    "WHERE user_id=? AND created_at>=? AND kind IN ('download_premium','refund_premium')",
                    (user_id, day_start),
                )
                used_row = await cursor.fetchone()
                await cursor.close()
                if premium:
                    return max(0, int(user["premium_daily_mb"] or 2000) * MB - int(used_row["used"]))
                return max(0, int(user["traffic_bytes"] or 0))
            cursor = await conn.execute("SELECT * FROM users WHERE id=?", (user_id,))
            user = await cursor.fetchone()
            await cursor.close()
            if user is None or user["banned_at"]:
                raise QuotaError("دسترسی حساب شما مسدود شده است.", code="banned")
            premium = is_premium_row(dict(user), now_dt)
            if premium:
                cursor = await conn.execute(
                    "SELECT COALESCE(SUM(-delta_bytes), 0) AS used FROM quota_events "
                    "WHERE user_id=? AND created_at>=? AND kind IN ('download_premium','refund_premium')",
                    (user_id, day_start),
                )
                used_row = await cursor.fetchone()
                await cursor.close()
                used = max(0, int(used_row["used"]))
                allowance = int(user["premium_daily_mb"] or 2000) * MB
                if size > allowance - used:
                    raise QuotaError(
                        "حجم این فایل از باقی‌مانده ترافیک امروز شما بیشتر است. فایل کوچک‌تری انتخاب کنید یا فردا دوباره تلاش کنید.",
                        code="traffic_limit",
                    )
                await conn.execute(
                    "INSERT INTO quota_events(user_id, job_id, kind, delta_bytes, note, created_at) "
                    "VALUES(?, ?, 'download_premium', ?, 'delivery', ?)",
                    (user_id, job_id, -size, iso(now_dt)),
                )
                remaining = allowance - used - size
            else:
                if not free_download_enabled:
                    raise QuotaError("دانلود ویژه کاربران پریمیوم است.", code="premium_required")
                balance = int(user["traffic_bytes"] or 0)
                if size > balance:
                    raise QuotaError(
                        "حجم این فایل از باقی‌مانده ترافیک رایگان شما بیشتر است. فایل کوچک‌تری انتخاب کنید یا اشتراک تهیه کنید.",
                        code="traffic_limit",
                    )
                await conn.execute(
                    "UPDATE users SET traffic_bytes=traffic_bytes-? WHERE id=? AND traffic_bytes>=?",
                    (size, user_id, size),
                )
                await conn.execute(
                    "INSERT INTO quota_events(user_id, job_id, kind, delta_bytes, note, created_at) "
                    "VALUES(?, ?, 'download_free', ?, 'delivery', ?)",
                    (user_id, job_id, -size, iso(now_dt)),
                )
                remaining = balance - size
            await conn.execute(
                "UPDATE jobs SET bytes_used=?, quota_state='settled' WHERE id=?",
                (size, job_id),
            )
        return remaining

    async def release_download(self, *, user_id: int, job_id: str) -> None:
        """Refund a charge for a job whose delivery did not complete."""
        async with self.db.tx() as conn:
            cursor = await conn.execute("SELECT * FROM jobs WHERE id=? AND user_id=?", (job_id, user_id))
            job = await cursor.fetchone()
            await cursor.close()
            if job is None or job["quota_state"] != "settled":
                return
            size = int(job["bytes_used"] or 0)
            cursor = await conn.execute(
                "SELECT kind FROM quota_events WHERE job_id=? AND kind IN ('download_free','download_premium') "
                "ORDER BY id DESC LIMIT 1",
                (job_id,),
            )
            event = await cursor.fetchone()
            await cursor.close()
            now = iso()
            if event is not None and event["kind"] == "download_free":
                await conn.execute("UPDATE users SET traffic_bytes=traffic_bytes+? WHERE id=?", (size, user_id))
                await conn.execute(
                    "INSERT INTO quota_events(user_id, job_id, kind, delta_bytes, note, created_at) "
                    "VALUES(?, ?, 'refund_free', ?, 'delivery_failed', ?)",
                    (user_id, job_id, size, now),
                )
            elif event is not None and event["kind"] == "download_premium":
                await conn.execute(
                    "INSERT INTO quota_events(user_id, job_id, kind, delta_bytes, note, created_at) "
                    "VALUES(?, ?, 'refund_premium', ?, 'delivery_failed', ?)",
                    (user_id, job_id, size, now),
                )
            await conn.execute(
                "UPDATE jobs SET bytes_used=0, quota_state='released' WHERE id=?", (job_id,)
            )

    async def refund_search(self, *, user_id: int, job_id: str) -> None:
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "SELECT search_reserved, quota_state FROM jobs WHERE id=? AND user_id=?", (job_id, user_id)
            )
            job = await cursor.fetchone()
            await cursor.close()
            if job is None or not job["search_reserved"] or job["quota_state"] != "active":
                return
            cursor = await conn.execute("SELECT * FROM users WHERE id=?", (user_id,))
            user = await cursor.fetchone()
            await cursor.close()
            if user is not None and not is_premium_row(dict(user)) and int(user["search_used"] or 0) > 0:
                await conn.execute(
                    "UPDATE users SET search_used=search_used-1 WHERE id=? AND search_used>0", (user_id,)
                )
            await conn.execute("UPDATE jobs SET quota_state='released' WHERE id=?", (job_id,))

    # --- Subscriptions ---------------------------------------------------
    async def grant_premium(
        self, user_id: int, *, days: int, source: str, reference: str, traffic_mb: int = 2000
    ) -> str:
        now_dt = now_utc()
        free_bytes = await self._free_bytes()
        async with self.db.tx() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO users(id, traffic_bytes, created_at, last_seen_at) VALUES(?, ?, ?, ?)",
                (user_id, free_bytes, iso(now_dt), iso(now_dt)),
            )
            cursor = await conn.execute("SELECT premium_until FROM users WHERE id=?", (user_id,))
            row = await cursor.fetchone()
            await cursor.close()
            current = parse_iso(row["premium_until"]) if row else None
            base = current if current and current > now_dt else now_dt
            ends = base + timedelta(days=days)
            await conn.execute(
                "UPDATE users SET premium_until=?, premium_daily_mb=? WHERE id=?",
                (iso(ends), traffic_mb, user_id),
            )
            await conn.execute(
                "INSERT INTO subscriptions(user_id, source, reference, days, starts_at, ends_at, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (user_id, source, reference, days, iso(base), iso(ends), iso(now_dt)),
            )
        return iso(ends)

    async def _free_bytes(self) -> int:
        return await self.db.get_int("free_traffic_mb", 60) * MB

    async def revoke_premium(self, user_id: int) -> None:
        await self.db.execute("UPDATE users SET premium_until=NULL WHERE id=?", (user_id,))

    async def set_traffic_mb(self, user_id: int, mb: int) -> None:
        await self.db.execute("UPDATE users SET traffic_bytes=? WHERE id=?", (max(0, mb) * MB, user_id))

    async def reset_quota(self, user_id: int) -> None:
        now_dt = now_utc()
        day_start = tehran_day_start(now_dt)
        free_bytes = await self._free_bytes()
        async with self.db.tx() as conn:
            await conn.execute(
                "UPDATE users SET traffic_bytes=?, search_used=0, search_day=? WHERE id=?",
                (free_bytes, tehran_day(now_dt), user_id),
            )
            cursor = await conn.execute(
                "SELECT COALESCE(SUM(-delta_bytes), 0) AS used FROM quota_events "
                "WHERE user_id=? AND created_at>=? AND kind IN ('download_premium','refund_premium')",
                (user_id, day_start),
            )
            row = await cursor.fetchone()
            await cursor.close()
            used = max(0, int(row["used"])) if row else 0
            if used > 0:
                await conn.execute(
                    "INSERT INTO quota_events(user_id, kind, delta_bytes, note, created_at) "
                    "VALUES(?, 'refund_premium', ?, 'admin_reset', ?)",
                    (user_id, used, iso(now_dt)),
                )

    # --- Coupons ---------------------------------------------------------
    async def create_coupon(self, code: str, percent: int, max_uses: int, expires_at: str | None) -> None:
        await self.db.execute(
            "INSERT INTO coupons(code, percent, active, expires_at, max_uses, used, created_at) "
            "VALUES(?, ?, 1, ?, ?, 0, ?)",
            (code, percent, expires_at, max_uses, iso()),
        )

    async def create_order(self, user_id: int, plan_id: int, coupon_code: str | None = None) -> dict[str, Any]:
        now_dt = now_utc()
        async with self.db.tx() as conn:
            cursor = await conn.execute("SELECT * FROM plans WHERE id=? AND active=1", (plan_id,))
            plan = await cursor.fetchone()
            await cursor.close()
            if plan is None:
                raise QuotaError("این طرح در حال حاضر فعال نیست.")
            amount = int(plan["price_irr"])
            percent = 0
            applied_code: str | None = None
            if coupon_code:
                cursor = await conn.execute("SELECT * FROM coupons WHERE code=? AND active=1", (coupon_code,))
                coupon = await cursor.fetchone()
                await cursor.close()
                expired = coupon is not None and coupon["expires_at"] and parse_iso(coupon["expires_at"]) <= now_dt
                if coupon is None or expired or int(coupon["used"]) >= int(coupon["max_uses"]):
                    raise QuotaError("کد تخفیف معتبر نیست یا ظرفیت استفاده از آن تمام شده است.")
                percent = int(coupon["percent"])
                applied_code = str(coupon["code"])
            amount = max(1, round(amount * (100 - percent) / 100))
            order_id = secrets.token_hex(8)
            payload = f"ord:{order_id}:{secrets.token_hex(4)}"
            await conn.execute(
                "INSERT INTO orders(id, user_id, plan_id, plan_title, amount_irr, currency, days, traffic_mb, "
                "payload, coupon_code, status, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, 'IRR', ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    order_id,
                    user_id,
                    plan_id,
                    plan["title"],
                    amount,
                    plan["days"],
                    plan["traffic_mb"],
                    payload,
                    applied_code,
                    iso(now_dt),
                    iso(now_dt),
                ),
            )
            order = {
                "id": order_id,
                "user_id": user_id,
                "plan_id": plan_id,
                "plan_title": plan["title"],
                "amount_irr": amount,
                "currency": "IRR",
                "days": plan["days"],
                "traffic_mb": plan["traffic_mb"],
                "payload": payload,
                "coupon_code": applied_code,
                "status": "pending",
                "discount_percent": percent,
            }
        return order

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        return await self.db.fetchone("SELECT * FROM orders WHERE id=?", (order_id,))

    async def mark_precheckout(self, payload: str, precheckout_id: str) -> dict[str, Any] | None:
        now = iso()
        async with self.db.tx() as conn:
            cursor = await conn.execute("SELECT * FROM orders WHERE payload=?", (payload,))
            order = await cursor.fetchone()
            await cursor.close()
            if order is None:
                return None
            await conn.execute(
                "UPDATE orders SET precheckout_tx_id=?, updated_at=? WHERE id=? AND status='pending'",
                (precheckout_id, now, order["id"]),
            )
            result = dict(order)
            result["precheckout_tx_id"] = precheckout_id
            return result

    async def set_search_reserved(self, job_id: str, reserved: bool) -> None:
        await self.db.execute("UPDATE jobs SET search_reserved=? WHERE id=?", (1 if reserved else 0, job_id))

    async def activate_payment(self, payment: dict[str, Any], *, source: str = "invoice") -> tuple[bool, dict[str, Any] | None]:
        """Idempotently mark an order paid and extend premium in one transaction."""
        payload = str(payment.get("invoice_payload") or "")
        charge_id = str(payment.get("telegram_payment_charge_id") or "")
        provider_charge_id = str(payment.get("provider_payment_charge_id") or "")
        total_amount = int(payment.get("total_amount") or 0)
        currency = str(payment.get("currency") or "")
        if not payload or not charge_id:
            return False, None
        now_dt = now_utc()
        free_traffic_mb = await self.db.get_int("free_traffic_mb", 60)
        async with self.db.tx() as conn:
            cursor = await conn.execute("SELECT * FROM orders WHERE payload=?", (payload,))
            order = await cursor.fetchone()
            await cursor.close()
            if order is None:
                return False, None
            if currency != order["currency"]:
                return False, dict(order)
            if total_amount != int(order["amount_irr"]):
                return False, dict(order)
            if order["status"] == "paid":
                if order["telegram_charge_id"] == charge_id:
                    return True, {"order": dict(order)}
                return False, dict(order)
            cursor = await conn.execute(
                "SELECT id FROM orders WHERE telegram_charge_id=? AND id<>?", (charge_id, order["id"])
            )
            duplicate = await cursor.fetchone()
            await cursor.close()
            if duplicate is not None:
                return False, dict(order)
            user_id = int(order["user_id"])
            cursor = await conn.execute("SELECT premium_until FROM users WHERE id=?", (user_id,))
            user = await cursor.fetchone()
            await cursor.close()
            if user is None:
                free_bytes = int(free_traffic_mb) * MB
                await conn.execute(
                    "INSERT INTO users(id, traffic_bytes, created_at, last_seen_at) VALUES(?, ?, ?, ?)",
                    (user_id, free_bytes, iso(now_dt), iso(now_dt)),
                )
                current = None
            else:
                current = parse_iso(user["premium_until"])
            base = current if current and current > now_dt else now_dt
            ends = base + timedelta(days=int(order["days"]))
            await conn.execute(
                "UPDATE users SET premium_until=?, premium_daily_mb=? WHERE id=?",
                (iso(ends), int(order["traffic_mb"]), user_id),
            )
            await conn.execute(
                "INSERT INTO subscriptions(user_id, source, reference, days, starts_at, ends_at, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    source,
                    f"{charge_id}:{order['id']}",
                    int(order["days"]),
                    iso(base),
                    iso(ends),
                    iso(now_dt),
                ),
            )
            await conn.execute(
                "UPDATE orders SET status='paid', telegram_charge_id=?, provider_charge_id=?, "
                "paid_at=?, updated_at=? WHERE id=?",
                (charge_id, provider_charge_id or None, iso(now_dt), iso(now_dt), order["id"]),
            )
            if order["coupon_code"]:
                await conn.execute(
                    "UPDATE coupons SET used=used+1 WHERE code=? AND used<max_uses",
                    (order["coupon_code"],),
                )
            result = dict(order)
            result.update(
                {
                    "status": "paid",
                    "telegram_charge_id": charge_id,
                    "provider_charge_id": provider_charge_id,
                    "paid_at": iso(now_dt),
                    "premium_until": iso(ends),
                }
            )
            results = {
                "order": result,
                "ends_at": iso(ends),
                "user_id": user_id,
                "days": int(order["days"]),
                "traffic_mb": int(order["traffic_mb"]),
            }
            return True, results

    async def activate_order_by_id(self, order_id: str, charge_ref: str) -> tuple[bool, dict[str, Any] | None]:
        order = await self.get_order(order_id)
        if order is None:
            return False, None
        return await self.activate_payment(
            {
                "invoice_payload": order["payload"],
                "telegram_payment_charge_id": f"reconcile:{charge_ref}",
                "total_amount": order["amount_irr"],
                "currency": order["currency"],
            },
            source="reconcile",
        )

    async def cancel_order(self, order_id: str, user_id: int) -> None:
        await self.db.execute(
            "UPDATE orders SET status='cancelled', updated_at=? WHERE id=? AND user_id=? AND status='pending'",
            (iso(), order_id, user_id),
        )

    async def apply_coupon_to_order(self, order_id: str, user_id: int, code: str | None) -> dict[str, Any] | None:
        """Replace a pending order's coupon and recompute its amount atomically."""
        now_dt = now_utc()
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "SELECT * FROM orders WHERE id=? AND user_id=? AND status='pending'", (order_id, user_id)
            )
            order = await cursor.fetchone()
            await cursor.close()
            if order is None:
                raise QuotaError("سفارش قابل ویرایش نیست.")
            cursor = await conn.execute("SELECT * FROM plans WHERE id=?", (order["plan_id"],))
            plan = await cursor.fetchone()
            await cursor.close()
            if plan is None:
                raise QuotaError("طرح سفارش پیدا نشد.")
            percent = 0
            applied: str | None = None
            if code:
                normalized = normalize_code(code)
                if not normalized:
                    raise QuotaError("کد تخفیف معتبر نیست یا ظرفیت استفاده از آن تمام شده است.")
                code = normalized
                cursor = await conn.execute("SELECT * FROM coupons WHERE code=? AND active=1", (code,))
                coupon = await cursor.fetchone()
                await cursor.close()
                expired = coupon is not None and coupon["expires_at"] and parse_iso(coupon["expires_at"]) <= now_dt
                if coupon is None or expired or int(coupon["used"]) >= int(coupon["max_uses"]):
                    raise QuotaError("کد تخفیف معتبر نیست یا ظرفیت استفاده از آن تمام شده است.")
                percent = int(coupon["percent"])
                applied = str(coupon["code"])
            amount = max(1, round(int(plan["price_irr"]) * (100 - percent) / 100))
            await conn.execute(
                "UPDATE orders SET coupon_code=?, amount_irr=?, updated_at=? WHERE id=?",
                (applied, amount, iso(now_dt), order_id),
            )
            result = dict(order)
            result.update({"coupon_code": applied, "amount_irr": amount, "discount_percent": percent})
            return result
