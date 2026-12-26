from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .ads import AdService
from .api import BaleAPI
from .backups import BackupManager
from .broadcasts import BroadcastService
from .config import Config
from .delivery import Delivery, DeliveryError
from .jobs import JobManager, ikb
from .payments import PaymentService
from .quota import QuotaService, tehran_day_start
from .services.errors import ServiceError
from .services.github import (
    ADMIN_FILE_MAX_BYTES,
    normalize_repo_path,
    validate_branch,
    validate_secret_name,
)
from .storage import SETTING_DEFAULTS, Database
from .util import (
    TEHRAN,
    esc,
    format_bytes,
    format_tehran,
    iso,
    normalize_code,
    normalize_digits,
    now_utc,
    safe_url,
)

log = logging.getLogger("bale_bot.admin")

ROLE_LABELS = {"owner": "مالک", "admin": "مدیر", "support": "پشتیبان"}
SETTING_LABELS: dict[str, str] = {
    "free_search_limit": "سهمیه جستجوی روزانه کاربر رایگان",
    "free_download_enabled": "فعال بودن دانلود برای کاربر رایگان",
    "free_traffic_mb": "ترافیک هدیه کاربر رایگان (مگابایت)",
    "allowed_qualities": "کیفیت‌های مجاز یوتیوب",
    "allow_audio": "اجازه دانلود صوت",
    "max_upload_bytes": "سقف حجم ارسال هر فایل (بایت)",
    "max_download_bytes": "سقف حجم دانلود (بایت)",
    "metadata_workers": "تعداد پردازشگر متادیتا",
    "download_workers": "تعداد پردازشگر دانلود",
    "queue_max": "حداکثر طول صف",
    "active_jobs_per_user": "حداکثر کار هم‌زمان هر کاربر",
    "hourly_jobs_limit": "سقف درخواست ساعتی هر کاربر",
    "max_yt_duration": "حداکثر مدت ویدیو (ثانیه)",
    "max_tg_posts": "حداکثر پست تلگرام",
    "max_tg_media": "حداکثر رسانه تلگرام",
    "search_results": "تعداد نتایج جستجو",
    "ads_enabled": "فعال بودن تبلیغات",
    "ads_frequency_per_day": "سقف نمایش تبلیغ در روز برای هر کاربر",
    "job_timeout": "مهلت اجرای هر کار (ثانیه)",
    "job_attempts": "حداکثر تلاش برای هر کار",
    "search_cache_ttl": "مدت کش جستجو (ثانیه)",
    "maintenance": "حالت تعمیر (توقف سرویس کاربران)",
}
SETTING_ORDER = list(SETTING_DEFAULTS.keys())
SETTING_BOUNDS: dict[str, tuple[int, int]] = {
    "free_search_limit": (0, 1000),
    "free_traffic_mb": (0, 1_000_000),
    "max_upload_bytes": (1_000_000, 49_000_000),
    "max_download_bytes": (1_000_000, 2_000_000_000),
    "metadata_workers": (1, 8),
    "download_workers": (1, 8),
    "queue_max": (1, 1000),
    "active_jobs_per_user": (1, 10),
    "hourly_jobs_limit": (1, 10000),
    "max_yt_duration": (60, 43200),
    "max_tg_posts": (1, 10),
    "max_tg_media": (0, 10),
    "search_results": (1, 10),
    "ads_frequency_per_day": (0, 50),
    "job_timeout": (30, 3600),
    "job_attempts": (1, 5),
    "search_cache_ttl": (0, 86400),
}
QUALITY_CHOICES = {"144", "240", "360", "480", "720", "1080", "1440", "2160"}
OWNER_ONLY = {"admins", "aadd", "adminadd", "asetrole", "arm", "backup", "bnow", "bsnaps"}
SUPPORT_ACTIONS = {"home", "dash", "exit", "tickets", "tview", "treply"}
GH_CONTENT_SESSIONS = {"adm_gh_new_content", "adm_gh_edit", "adm_gh_sec_value"}
GH_WORKFLOW_ACTIVE_STATES = {"queued", "in_progress", "waiting", "pending", "requested"}
ITEMS_PER_PAGE = 8


def _ts(value: Any) -> str:
    try:
        return datetime.fromtimestamp(float(value), TEHRAN).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "نامشخص"


def _short(value: Any, limit: int = 60) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class AdminPanel:
    def __init__(
        self,
        bot: Any,
        db: Database,
        config: Config,
        api: BaleAPI,
        quota: QuotaService,
        delivery: Delivery,
        backups: BackupManager,
        payments: PaymentService,
        manager: JobManager,
        ads: AdService,
        broadcasts: BroadcastService,
    ) -> None:
        self.bot = bot
        self.db = db
        self.config = config
        self.api = api
        self.quota = quota
        self.delivery = delivery
        self.backups = backups
        self.payments = payments
        self.manager = manager
        self.github = getattr(manager, "github", None)
        self.ads = ads
        self.broadcasts = broadcasts
        self._tasks: set[asyncio.Task[Any]] = set()

    # --- Role and helpers ------------------------------------------------
    async def role_for(self, user_id: int) -> str | None:
        if user_id in self.config.owners:
            return "owner"
        row = await self.db.fetchone("SELECT role FROM admin_members WHERE user_id=?", (user_id,))
        if row and row["role"] in {"owner", "admin", "support"}:
            return "owner" if row["role"] == "owner" else str(row["role"])
        return None

    async def _send(self, chat_id: int, text: str, keyboard: dict[str, Any] | None = None) -> None:
        try:
            await self.delivery.send_text(chat_id, text, keyboard)
        except DeliveryError as exc:
            log.warning("admin send failed: %s", exc)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # --- Entrypoints -----------------------------------------------------
    async def handle_command(self, user_id: int, chat_id: int, role: str | None) -> None:
        if not role:
            await self._send(chat_id, "⛔ دسترسی به پنل مدیریت ندارید.")
            return
        await self.db.clear_session(user_id, chat_id)
        await self._show_home(user_id, chat_id, role)

    async def handle_callback(
        self,
        update: dict[str, Any],
        cb: dict[str, Any],
        data: str,
        user_id: int,
        chat_id: int,
        message_id: int,
        answer: Any,
        role: str | None,
    ) -> None:
        if not role:
            await answer("دسترسی ندارید.", alert=True)
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else "home"
        args = parts[2:]
        if role == "support" and action not in SUPPORT_ACTIONS:
            await answer("این بخش برای نقش پشتیبان در دسترس نیست.", alert=True)
            return
        if (action in OWNER_ONLY or action.startswith("gh")) and role != "owner":
            await answer("این عملیات فقط برای مالک ربات مجاز است.", alert=True)
            return
        await answer()
        try:
            await self._dispatch_callback(action, args, user_id, chat_id, role, message_id)
        except Exception:  # noqa: BLE001
            log.exception("admin callback failed: %s", data)
            await self._send(chat_id, "⚠️ خطایی در اجرای عملیات رخ داد. جزئیات در لاگ ثبت شد.")

    async def handle_choice(
        self,
        update: dict[str, Any],
        choice: dict[str, Any],
        action: str,
        user_id: int,
        chat_id: int,
        message_id: int,
        answer: Any,
        role: str | None,
    ) -> None:
        kind = choice.get("kind")
        if kind not in {"adm_restore", "adm_gh"}:
            await answer("گزینه نامعتبر است.", alert=True)
            return
        if role != "owner":
            message = (
                "بازگردانی پایگاه داده فقط برای مالک ربات مجاز است."
                if kind == "adm_restore"
                else "مدیریت گیت‌هاب فقط برای مالک ربات مجاز است."
            )
            await answer(message, alert=True)
            return
        if kind == "adm_gh":
            await self._handle_gh_choice(choice, action, user_id, chat_id, answer)
            return
        name = str(choice.get("payload", {}).get("name") or "")
        if not name:
            await answer("نسخه پشتیبان نامعتبر است.", alert=True)
            return
        if action == "r1":
            await self.db.drop_choice(choice["id"])
            token = await self.db.add_choice(user_id, chat_id, "adm_restore", {"name": name}, ttl=600)
            warn = (
                "⚠️ <b>تأیید بازگردانی پایگاه داده</b>\n\n"
                f"نسخه انتخاب‌شده: <code>{esc(name, 90)}</code>\n\n"
                "با تأیید نهایی، این نسخه اعتبارسنجی و به‌عنوان جدیدترین نسخه ثبت می‌شود، سپس ربات متوقف شده و "
                "نسخه جدید به‌صورت خودکار راه‌اندازی می‌گردد. تغییرات پس از این نسخه از بین می‌رود.\n\n"
                "آیا مطمئن هستید؟"
            )
            keyboard = ikb([
                [{"text": "♻️ تأیید نهایی بازگردانی", "callback_data": f"c:{token}:r2"}],
                [{"text": "❌ انصراف", "callback_data": "adm:backup"}],
            ])
            await answer("تأیید نهایی لازم است.")
            await self._send(chat_id, warn, keyboard)
            return
        if action == "r2":
            await self.db.drop_choice(choice["id"])
            await answer("بازگردانی آغاز شد…")
            self._spawn(self._run_restore(chat_id, user_id, name))
            return
        await answer("گزینه نامعتبر است.", alert=True)

    async def handle_message(self, message: dict[str, Any], user_id: int, chat_id: int, session: dict[str, Any]) -> None:
        role = await self.role_for(user_id)
        if not role:
            await self.db.clear_session(user_id, chat_id)
            return
        action = str(session.get("action") or "")
        payload = session.get("payload") or {}
        raw_text = str(message.get("text") or "")
        text = raw_text.strip()
        if action.startswith("adm_gh") and role != "owner":
            await self.db.clear_session(user_id, chat_id)
            return
        if action in GH_CONTENT_SESSIONS:
            if text.lower() == "/cancel":
                await self.db.clear_session(user_id, chat_id)
                await self._send(
                    chat_id,
                    "عملیات لغو شد.",
                    ikb([[{"text": "🔙 بازگشت به گیت‌هاب", "callback_data": "adm:gh"}]]),
                )
                return
        elif text.startswith("/"):
            await self.db.clear_session(user_id, chat_id)
            if text.startswith("/admin"):
                await self._show_home(user_id, chat_id, role)
            else:
                await self._send(chat_id, "عملیات لغو شد. برای بازگشت به پنل /admin را بفرستید.")
            return
        try:
            if action == "adm_users_search":
                await self.db.clear_session(user_id, chat_id)
                await self._users_search(chat_id, text)
            elif action == "adm_grant":
                await self._session_grant(user_id, chat_id, payload, text)
            elif action == "adm_traffic":
                await self._session_traffic(user_id, chat_id, payload, text)
            elif action == "adm_plan_add":
                await self._session_plan_add(user_id, chat_id, text)
            elif action == "adm_plan_edit":
                await self._session_plan_edit(user_id, chat_id, payload, text)
            elif action == "adm_coupon_add":
                await self._session_coupon_add(user_id, chat_id, text)
            elif action == "adm_channel_add":
                await self._session_channel_add(user_id, chat_id, text)
            elif action in {"adm_ad_content", "adm_bc_content"}:
                await self._session_capture_content(user_id, chat_id, session, message)
            elif action == "adm_ad_meta":
                await self._session_ad_meta(user_id, chat_id, payload, text)
            elif action == "adm_ticket_reply":
                await self._session_ticket_reply(user_id, chat_id, payload, text)
            elif action == "adm_setting":
                await self._session_setting(user_id, chat_id, payload, text)
            elif action == "adm_admin_add":
                await self._session_admin_add(user_id, chat_id, text)
            elif action == "adm_gh_new_path":
                await self._session_gh_new_path(user_id, chat_id, payload, text)
            elif action == "adm_gh_new_content":
                await self._session_gh_new_content(user_id, chat_id, payload, message)
            elif action == "adm_gh_edit":
                await self._session_gh_edit(user_id, chat_id, payload, message)
            elif action == "adm_gh_run":
                await self._session_gh_run(user_id, chat_id, payload, text)
            elif action == "adm_gh_sec_name":
                await self._session_gh_sec_name(user_id, chat_id, text)
            elif action == "adm_gh_sec_value":
                await self._session_gh_sec_value(user_id, chat_id, payload, message, raw_text)
            else:
                await self.db.clear_session(user_id, chat_id)
                await self._send(chat_id, "جلسه نامعتبر بود. از /admin دوباره شروع کنید.")
        except Exception:  # noqa: BLE001
            log.exception("admin session failed: %s", action)
            await self.db.clear_session(user_id, chat_id)
            await self._send(chat_id, "⚠️ خطایی رخ داد. عملیات لغو شد.")

    # --- Callback dispatcher --------------------------------------------
    async def _dispatch_callback(
        self, action: str, args: list[str], user_id: int, chat_id: int, role: str, message_id: int
    ) -> None:
        if action.startswith("gh"):
            await self.db.clear_session(user_id, chat_id)
            await self._dispatch_github_callback(action, args, user_id, chat_id)
            return
        if action in {"home", "dash"}:
            await self._show_home(user_id, chat_id, role)
        elif action == "exit":
            await self.db.clear_session(user_id, chat_id)
            await self.bot._send(chat_id, "از پنل مدیریت خارج شدید. منوی اصلی:", self.bot.main_keyboard(bool(role)))
        elif action == "users":
            await self.db.set_session(user_id, chat_id, "adm_users_search", {}, ttl=600)
            await self._send(
                chat_id,
                "🔍 <b>جستجوی کاربر</b>\n\nشناسه عددی، نام کاربری یا بخشی از نام را بفرستید:",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:home"}]]),
            )
        elif action == "ulist":
            offset = int(args[0]) if args and args[0].isdigit() else 0
            await self._users_recent(chat_id, offset)
        elif action == "u":
            await self._user_card(chat_id, int(args[0]), role)
        elif action == "uacts":
            await self._user_actions(chat_id, int(args[0]), role)
        elif action in {"uban", "uunban", "urevoke", "ureset"}:
            await self._user_quick_action(action, int(args[0]), user_id, chat_id)
        elif action in {"ugrant", "utraffic"}:
            target = int(args[0])
            if action == "ugrant":
                await self.db.set_session(user_id, chat_id, "adm_grant", {"user_id": target}, ttl=600)
                await self._send(
                    chat_id,
                    f"💎 <b>اعطای اشتراک به کاربر <code>{target}</code></b>\n\n"
                    "تعداد روز و در صورت تمایل ترافیک روزانه (مگابایت) را به شکل زیر بفرستید:\n"
                    "<code>30 2000</code>\n(اگر ترافیک نوشته نشود ۲۰۰۰ مگابایت استفاده می‌شود.)",
                    ikb([[{"text": "❌ انصراف", "callback_data": f"adm:u:{target}"}]]),
                )
            else:
                await self.db.set_session(user_id, chat_id, "adm_traffic", {"user_id": target}, ttl=600)
                await self._send(
                    chat_id,
                    f"📦 <b>تنظیم ترافیک هدیه کاربر <code>{target}</code></b>\n\nمقدار ترافیک را به مگابایت بفرستید:",
                    ikb([[{"text": "❌ انصراف", "callback_data": f"adm:u:{target}"}]]),
                )
        elif action == "uroles":
            await self._user_roles_menu(chat_id, int(args[0]))
        elif action == "usetrole":
            await self._set_user_role(int(args[0]), args[1], user_id, chat_id)
        elif action == "plans":
            await self._plans_list(chat_id)
        elif action == "padd":
            await self.db.set_session(user_id, chat_id, "adm_plan_add", {}, ttl=600)
            await self._send(
                chat_id,
                "➕ <b>افزودن طرح</b>\n\nعنوان، قیمت (ریال)، تعداد روز و ترافیک روزانه (مگابایت) را با | جدا کنید:\n"
                "<code>اشتراک ۳۰ روزه | 100000 | 30 | 2000</code>",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:plans"}]]),
            )
        elif action == "pedit":
            plan = await self.db.fetchone("SELECT * FROM plans WHERE id=?", (int(args[0]),))
            if plan is None:
                await self._send(chat_id, "طرح پیدا نشد.")
                return
            await self.db.set_session(user_id, chat_id, "adm_plan_edit", {"id": int(plan["id"])}, ttl=600)
            await self._send(
                chat_id,
                "✏️ <b>ویرایش طرح</b>\n\nمقادیر جدید را با | جدا کنید:\n"
                f"فعلی: <code>{esc(plan['title'], 60)} | {int(plan['price_irr'])} | {int(plan['days'])} | {int(plan['traffic_mb'])}</code>",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:plans"}]]),
            )
        elif action == "ptoggle":
            await self.db.execute("UPDATE plans SET active=CASE active WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (int(args[0]),))
            await self.db.audit(user_id, "admin.plan.toggle", args[0])
            await self._plans_list(chat_id)
        elif action == "pdel":
            await self.db.execute("DELETE FROM plans WHERE id=?", (int(args[0]),))
            await self.db.audit(user_id, "admin.plan.delete", args[0])
            await self._plans_list(chat_id)
        elif action == "coupons":
            await self._coupons_list(chat_id)
        elif action == "cadd":
            await self.db.set_session(user_id, chat_id, "adm_coupon_add", {}, ttl=600)
            await self._send(
                chat_id,
                "➕ <b>افزودن کد تخفیف</b>\n\nبه شکل زیر بفرستید:\n<code>OFF20 | 20 | 50 | 30</code>\n"
                "کد | درصد تخفیف | حداکثر استفاده | مدت اعتبار به روز (۰ یعنی بدون انقضا)",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:coupons"}]]),
            )
        elif action == "ctoggle":
            code = args[0]
            await self.db.execute("UPDATE coupons SET active=CASE active WHEN 1 THEN 0 ELSE 1 END WHERE code=?", (code,))
            await self.db.audit(user_id, "admin.coupon.toggle", code)
            await self._coupons_list(chat_id)
        elif action == "cdel":
            code = args[0]
            await self.db.execute("DELETE FROM coupons WHERE code=?", (code,))
            await self.db.audit(user_id, "admin.coupon.delete", code)
            await self._coupons_list(chat_id)
        elif action == "settings":
            await self._settings_page(chat_id, 0)
        elif action == "setpg":
            await self._settings_page(chat_id, int(args[0]) if args else 0)
        elif action == "edit":
            key = args[0]
            if key not in SETTING_DEFAULTS:
                await self._send(chat_id, "تنظیم ناشناخته.")
                return
            await self.db.set_session(user_id, chat_id, "adm_setting", {"key": key}, ttl=600)
            current = await self.db.get_setting(key)
            await self._send(
                chat_id,
                f"⚙️ <b>ویرایش تنظیم</b>\n\n{esc(SETTING_LABELS.get(key, key), 70)}\n"
                f"کلید: <code>{esc(key, 40)}</code>\nمقدار فعلی: <code>{esc(current, 80)}</code>\n\nمقدار جدید را بفرستید:",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:settings"}]]),
            )
        elif action == "channels":
            await self._channels_list(chat_id)
        elif action == "chadd":
            await self.db.set_session(user_id, chat_id, "adm_channel_add", {}, ttl=600)
            await self._send(
                chat_id,
                "➕ <b>افزودن کانال</b>\n\nبه شکل زیر بفرستید:\n"
                "<code>featured | عنوان | @username | https://ble.ir/username</code>\n"
                "نوع کانال: <code>featured</code> (پیشنهادی) یا <code>mandatory</code> (عضویت اجباری)\n"
                "نشانی اختیاری است.",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:channels"}]]),
            )
        elif action == "chtoggle":
            await self.db.execute("UPDATE channels SET enabled=CASE enabled WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (int(args[0]),))
            await self.db.audit(user_id, "admin.channel.toggle", args[0])
            self.bot.invalidate_join_cache()
            await self._channels_list(chat_id)
        elif action == "chdel":
            await self.db.execute("DELETE FROM channels WHERE id=?", (int(args[0]),))
            await self.db.audit(user_id, "admin.channel.delete", args[0])
            self.bot.invalidate_join_cache()
            await self._channels_list(chat_id)
        elif action == "ads":
            await self._ads_list(chat_id)
        elif action == "aadd":
            await self.db.set_session(user_id, chat_id, "adm_ad_content", {}, ttl=900)
            await self._send(
                chat_id,
                "📢 <b>ساخت تبلیغ جدید — مرحله ۱ از ۲</b>\n\n"
                "متن تبلیغ را بفرستید یا یک عکس/ویدیو همراه با کپشن ارسال کنید.",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:ads"}]]),
            )
        elif action in {"atoggle", "aarchive", "adel"}:
            ad_id = int(args[0])
            if action == "atoggle":
                await self.db.execute("UPDATE ads SET active=CASE active WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (ad_id,))
            elif action == "aarchive":
                await self.db.execute("UPDATE ads SET archived=1, active=0 WHERE id=?", (ad_id,))
            else:
                await self.db.execute("DELETE FROM ads WHERE id=?", (ad_id,))
            await self.db.audit(user_id, f"admin.ad.{action}", str(ad_id))
            await self._ads_list(chat_id)
        elif action == "bcasts":
            await self._broadcasts_list(chat_id)
        elif action == "badd":
            await self.db.set_session(user_id, chat_id, "adm_bc_content", {}, ttl=900)
            await self._send(
                chat_id,
                "📣 <b>ارسال گروهی جدید — مرحله ۱ از ۲</b>\n\n"
                "متن پیام را بفرستید یا یک عکس/ویدیو همراه با کپشن ارسال کنید.",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:bcasts"}]]),
            )
        elif action == "bcaud":
            aud = args[0] if args else ""
            if aud not in {"all", "free", "premium"}:
                await self._send(chat_id, "مخاطب نامعتبر است.")
                return
            session = await self.db.get_session(user_id, chat_id)
            if not session or session["action"] != "adm_bc_aud":
                await self._send(chat_id, "جلسه ارسال گروهی منقضی شده است. از ابتدا شروع کنید.")
                return
            payload = session.get("payload") or {}
            await self.db.clear_session(user_id, chat_id)
            try:
                broadcast_id, count = await self.broadcasts.create(
                    user_id,
                    content_type=str(payload.get("content_type") or "text"),
                    text=str(payload.get("text") or ""),
                    media_file_id=payload.get("media_file_id"),
                    audience=aud,
                )
            except ValueError as exc:
                await self._send(chat_id, f"⚠️ خطا: {exc}")
                return
            await self.db.audit(user_id, "admin.broadcast.create", str(broadcast_id), audience=aud, recipients=count)
            await self._send(
                chat_id,
                f"✅ پیام گروهی <b>#{broadcast_id}</b> با {count:,} گیرنده در صف قرار گرفت.\n"
                "از بخش «ارسال گروهی» می‌توانید وضعیت را ببینید یا متوقف/لغو کنید.",
                ikb([[{"text": "📣 لیست ارسال‌ها", "callback_data": "adm:bcasts"}]]),
            )
        elif action in {"bpause", "bresume", "bcancel"}:
            broadcast_id = int(args[0])
            result = await self.broadcasts.set_status(broadcast_id, action[1:])
            await self.db.audit(user_id, f"admin.broadcast.{action[1:]}", str(broadcast_id))
            await self._send(chat_id, result)
            await self._broadcasts_list(chat_id)
        elif action == "bview":
            broadcast_id = int(args[0])
            row = await self.db.fetchone("SELECT * FROM broadcasts WHERE id=?", (broadcast_id,))
            if row is None:
                await self._send(chat_id, "ارسال پیدا نشد.")
                return
            counts = await self.broadcasts.counts(broadcast_id)
            text = (
                f"📣 <b>ارسال #{broadcast_id}</b>\n\n"
                f"وضعیت: <b>{esc(row['status'], 20)}</b> • مخاطب: {esc(row['audience'], 10)}\n"
                f"نوع محتوا: {esc(row['content_type'], 10)}\n"
                f"✅ ارسال‌شده: {counts['sent']:,} • ⏳ در انتظار: {counts['pending']:,}\n"
                f"❌ ناموفق: {counts['failed']:,} • ⏭ رد شده: {counts.get('skipped', 0):,}\n"
                f"📝 متن: {esc(row['text'], 300) or '—'}\n"
                f"🕒 ساخته‌شده: {format_tehran(row['created_at'])}"
            )
            rows: list[list[dict[str, Any] | None]] = []
            status = str(row["status"])
            if status in {"queued", "running"}:
                rows.append([{"text": "⏸ توقف", "callback_data": f"adm:bpause:{broadcast_id}"}])
            if status == "paused":
                rows.append([{"text": "▶️ ادامه", "callback_data": f"adm:bresume:{broadcast_id}"}])
            if status in {"queued", "running", "paused"}:
                rows.append([{"text": "⛔️ لغو ارسال", "callback_data": f"adm:bcancel:{broadcast_id}"}])
            rows.append([{"text": "🔙 لیست ارسال‌ها", "callback_data": "adm:bcasts"}])
            await self._send(chat_id, text, ikb(rows))
        elif action == "tickets":
            offset = int(args[0]) if args and args[0].isdigit() else 0
            await self._tickets_list(chat_id, offset)
        elif action == "tview":
            await self._ticket_view(chat_id, int(args[0]), role)
        elif action == "treply":
            ticket_id = int(args[0])
            ticket = await self.db.fetchone("SELECT * FROM tickets WHERE id=?", (ticket_id,))
            if ticket is None or ticket["status"] != "open":
                await self._send(chat_id, "تیکت پیدا نشد یا بسته است.")
                return
            await self.db.set_session(user_id, chat_id, "adm_ticket_reply", {"ticket_id": ticket_id}, ttl=900)
            await self._send(
                chat_id,
                f"✍️ پاسخ خود را برای تیکت <b>#{ticket_id}</b> بنویسید:",
                ikb([[{"text": "❌ انصراف", "callback_data": f"adm:tview:{ticket_id}"}]]),
            )
        elif action == "tclose":
            ticket_id = int(args[0])
            ticket = await self.db.fetchone("SELECT * FROM tickets WHERE id=?", (ticket_id,))
            if ticket is None:
                await self._send(chat_id, "تیکت پیدا نشد.")
                return
            await self.db.execute("UPDATE tickets SET status='closed', updated_at=? WHERE id=?", (iso(), ticket_id))
            await self.db.audit(user_id, "admin.ticket.close", str(ticket_id))
            try:
                await self.delivery.send_text(int(ticket["user_id"]), f"🔒 تیکت <b>#{ticket_id}</b> شما بسته شد.")
            except DeliveryError:
                pass
            await self._ticket_view(chat_id, ticket_id, role)
        elif action == "jobs":
            await self._jobs_list(chat_id)
        elif action == "jcancel":
            job_id = args[0]
            job = await self.db.fetchone("SELECT * FROM jobs WHERE id=?", (job_id,))
            if job is None:
                await self._send(chat_id, "کار پیدا نشد.")
                return
            result = await self.manager.cancel_job(job_id, int(job["user_id"]))
            await self.db.audit(user_id, "admin.job.cancel", job_id)
            await self._send(chat_id, result)
            await self._jobs_list(chat_id)
        elif action == "orders":
            await self._orders_list(chat_id)
        elif action == "oview":
            await self._order_view(chat_id, args[0], role)
        elif action == "orecon":
            order_id = args[0]
            await self.db.audit(user_id, "admin.order.reconcile_request", order_id)
            await self._send(chat_id, f"⏳ استعلام سفارش <code>{esc(order_id, 24)}</code> آغاز شد؛ نتیجه به‌زودی ارسال می‌شود.")
            self._spawn(self._run_reconcile(chat_id, order_id, user_id))
        elif action == "omanual":
            order_id = args[0]
            await self.db.audit(user_id, "admin.order.manual_request", order_id)
            await self._send(chat_id, f"⏳ فعال‌سازی دستی سفارش <code>{esc(order_id, 24)}</code> آغاز شد…")
            self._spawn(self._run_manual(chat_id, order_id, user_id))
        elif action == "audit":
            offset = int(args[0]) if args and args[-1].isdigit() else 0
            await self._audit_list(chat_id, offset)
        elif action == "health":
            await self._health(chat_id)
        elif action == "backup":
            await self._backup_panel(chat_id)
        elif action == "bnow":
            await self._send(chat_id, "⏳ پشتیبان‌گیری آغاز شد…")
            self._spawn(self._run_backup_now(chat_id, user_id))
        elif action == "bsnaps":
            await self._backup_snapshots(chat_id, user_id, role)
        elif action == "admins":
            await self._admins_list(chat_id)
        elif action == "adminadd":
            await self.db.set_session(user_id, chat_id, "adm_admin_add", {}, ttl=600)
            await self._send(
                chat_id,
                "➕ <b>افزودن عضو کادر</b>\n\nشناسه عددی کاربر و نقش را بفرستید:\n"
                "<code>123456789 admin</code>\nنقش‌ها: <code>admin</code> یا <code>support</code>",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:admins"}]]),
            )
        elif action == "asetrole":
            target, new_role = int(args[0]), args[1]
            if new_role not in {"admin", "support"}:
                await self._send(chat_id, "نقش نامعتبر است.")
                return
            if target in self.config.owners:
                await self._send(chat_id, "نقش مالکان از طریق OWNER_IDS تعیین می‌شود و قابل تغییر نیست.")
                return
            await self.db.execute(
                "INSERT INTO admin_members(user_id, role, granted_by, created_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET role=excluded.role, granted_by=excluded.granted_by",
                (target, new_role, user_id, iso()),
            )
            await self.db.audit(user_id, "admin.role.set", str(target), role=new_role)
            await self._send(chat_id, f"نقش کاربر <code>{target}</code> به «{ROLE_LABELS[new_role]}» تغییر کرد.")
            await self._admins_list(chat_id)
        elif action == "arm":
            target = int(args[0])
            if target in self.config.owners:
                await self._send(chat_id, "مالک قابل حذف نیست.")
                return
            await self.db.execute("DELETE FROM admin_members WHERE user_id=?", (target,))
            await self.db.audit(user_id, "admin.role.remove", str(target))
            await self._send(chat_id, f"دسترسی کاربر <code>{target}</code> حذف شد.")
            await self._admins_list(chat_id)
        else:
            await self._send(chat_id, "عملیات ناشناخته است.")

    # --- Home / dashboard / health --------------------------------------
    async def _show_home(self, user_id: int, chat_id: int, role: str) -> None:
        async def scalar(sql: str, params: tuple[Any, ...] = ()) -> int:
            row = await self.db.fetchone(sql, params)
            return int(row["n"]) if row else 0

        today = tehran_day_start()
        users = await scalar("SELECT COUNT(*) AS n FROM users")
        new_today = await scalar("SELECT COUNT(*) AS n FROM users WHERE created_at>=?", (today,))
        premium = await scalar("SELECT COUNT(*) AS n FROM users WHERE premium_until IS NOT NULL AND premium_until>?", (iso(),))
        banned = await scalar("SELECT COUNT(*) AS n FROM users WHERE banned_at IS NOT NULL")
        jobs_queue = await scalar("SELECT COUNT(*) AS n FROM jobs WHERE status='queued'")
        jobs_run = await scalar("SELECT COUNT(*) AS n FROM jobs WHERE status='running'")
        pending_orders = await scalar("SELECT COUNT(*) AS n FROM orders WHERE status='pending'")
        paid_today_row = await self.db.fetchone(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount_irr), 0) AS total FROM orders WHERE status='paid' AND paid_at>=?",
            (today,),
        )
        paid_count = int(paid_today_row["n"]) if paid_today_row else 0
        paid_total = int(paid_today_row["total"]) if paid_today_row else 0
        open_tickets = await scalar("SELECT COUNT(*) AS n FROM tickets WHERE status='open'")
        active_ads = await scalar("SELECT COUNT(*) AS n FROM ads WHERE active=1 AND archived=0")
        maintenance = await self.db.get_bool("maintenance", False)
        revision = await self.db.meta_get("revision") or "0"
        last_backup = await self.db.meta_get("last_backup_name") or "—"
        text = (
            "🛠 <b>پنل مدیریت ربات</b>\n\n"
            f"👤 نقش شما: <b>{ROLE_LABELS.get(role, role)}</b>\n"
            f"👥 کاربران: {users:,} (امروز +{new_today:,}) • 💎 پریمیوم: {premium:,} • ⛔️ مسدود: {banned:,}\n"
            f"🧵 صف: {jobs_queue:,} • در حال اجرا: {jobs_run:,}\n"
            f"🧾 سفارش در انتظار: {pending_orders:,} • امروز پرداخت‌شده: {paid_count:,} ({paid_total:,} ریال)\n"
            f"🎫 تیکت باز: {open_tickets:,} • 📢 تبلیغ فعال: {active_ads:,}\n"
            f"🔧 حالت تعمیر: {'روشن ⚠️' if maintenance else 'خاموش'}\n"
            f"🗄 نسخه داده: {esc(revision, 12)} • آخرین پشتیبان: <code>{esc(last_backup, 48)}</code>"
        )
        if role == "support":
            rows = [
                [{"text": "🎫 تیکت‌ها", "callback_data": "adm:tickets"}],
                [{"text": "🔄 بروزرسانی", "callback_data": "adm:home"}, {"text": "🏠 خروج", "callback_data": "adm:exit"}],
            ]
        else:
            rows = [
                [{"text": "👥 کاربران", "callback_data": "adm:ulist:0"}, {"text": "🔍 جستجوی کاربر", "callback_data": "adm:users"}],
                [{"text": "💳 طرح‌ها", "callback_data": "adm:plans"}, {"text": "🏷 کدهای تخفیف", "callback_data": "adm:coupons"}],
                [{"text": "🧾 سفارش‌ها", "callback_data": "adm:orders"}, {"text": "🎫 تیکت‌ها", "callback_data": "adm:tickets"}],
                [{"text": "📢 تبلیغات", "callback_data": "adm:ads"}, {"text": "📣 ارسال گروهی", "callback_data": "adm:bcasts"}],
                [{"text": "⚙️ تنظیمات", "callback_data": "adm:settings"}, {"text": "📡 کانال‌ها", "callback_data": "adm:channels"}],
                [{"text": "🧵 کارها", "callback_data": "adm:jobs"}, {"text": "🩺 سلامت", "callback_data": "adm:health"}],
                [{"text": "🗂 لاگ", "callback_data": "adm:audit"}, {"text": "💾 پشتیبان‌گیری", "callback_data": "adm:backup"}],
            ]
            if role == "owner":
                rows.append([{"text": "👮 مدیران", "callback_data": "adm:admins"}, {"text": "🐙 گیت‌هاب", "callback_data": "adm:gh"}])
                rows.append([{"text": "🔄 بروزرسانی", "callback_data": "adm:home"}])
            else:
                rows.append([{"text": "🔄 بروزرسانی", "callback_data": "adm:home"}])
            rows.append([{"text": "🏠 خروج از پنل", "callback_data": "adm:exit"}])
        await self._send(chat_id, text, ikb(rows))

    async def _health(self, chat_id: int) -> None:
        rows = await self.db.fetchall("SELECT * FROM provider_health ORDER BY provider")
        lines = ["🩺 <b>سلامت سرویس‌ها</b>\n"]
        if not rows:
            lines.append("هنوز رویداد سلامتی ثبت نشده است.")
        for row in rows:
            icon = "✅" if row["status"] == "ok" else "⚠️"
            msg = esc(row["message"], 120) if row["message"] else ""
            lines.append(
                f"{icon} <b>{esc(row['provider'], 30)}</b> — {msg or row['status']}\n"
                f"   موفق: {format_tehran(row['last_success_at'])} • خطا: {format_tehran(row['last_error_at'])}"
            )
        lines.append(
            "\n⚙️ <b>پیکربندی</b>\n"
            f"💳 پرداخت: {'فعال' if self.config.payments_configured else 'غیرفعال'}\n"
            f"💾 پشتیبان مخزن: {'فعال' if self.config.backups_configured else 'غیرفعال'}\n"
            f"🔐 کلید قبلی رمزنگاری: {'ثبت شده' if self.config.state_key_previous else 'ثبت نشده'}\n"
            f"⏱ مهلت اجرا: {self.config.deadline_epoch or 'نامشخص'}"
        )
        await self._send(chat_id, "\n".join(lines), ikb([[{"text": "🔙 بازگشت", "callback_data": "adm:home"}]]))

    # --- Users -----------------------------------------------------------
    async def _users_search(self, chat_id: int, query: str) -> None:
        query = query.strip()
        if not query:
            await self._send(chat_id, "عبارت جستجو خالی است.")
            return
        digits = normalize_digits(query).lstrip("@")
        like = f"%{query.lstrip('@')}%"
        if digits.isdigit():
            rows = await self.db.fetchall(
                "SELECT * FROM users WHERE id=? OR username LIKE ? OR first_name LIKE ? ORDER BY last_seen_at DESC LIMIT 8",
                (int(digits), like, like),
            )
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM users WHERE username LIKE ? OR first_name LIKE ? ORDER BY last_seen_at DESC LIMIT 8",
                (like, like),
            )
        if not rows:
            await self._send(chat_id, "کاربری پیدا نشد.", ikb([[{"text": "🔍 جستجوی دیگر", "callback_data": "adm:users"}], [{"text": "🔙 بازگشت", "callback_data": "adm:home"}]]))
            return
        buttons = []
        for row in rows:
            label = f"👤 {row['id']} • {row['first_name'] or row['username'] or '—'}"
            buttons.append([{"text": label[:60], "callback_data": f"adm:u:{int(row['id'])}"}])
        buttons.append([{"text": "🔍 جستجوی دیگر", "callback_data": "adm:users"}, {"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, f"🔍 نتایج جستجو برای «{esc(query, 40)}»:", ikb(buttons))

    async def _users_recent(self, chat_id: int, offset: int) -> None:
        rows = await self.db.fetchall(
            "SELECT * FROM users ORDER BY last_seen_at DESC LIMIT ? OFFSET ?", (ITEMS_PER_PAGE, max(0, offset))
        )
        total_row = await self.db.fetchone("SELECT COUNT(*) AS n FROM users")
        total = int(total_row["n"]) if total_row else 0
        buttons = []
        for row in rows:
            label = f"👤 {row['id']} • {row['first_name'] or row['username'] or '—'}"
            buttons.append([{"text": label[:60], "callback_data": f"adm:u:{int(row['id'])}"}])
        nav: list[dict[str, Any] | None] = []
        if offset > 0:
            nav.append({"text": "⬅️ قبلی", "callback_data": f"adm:ulist:{max(0, offset - ITEMS_PER_PAGE)}"})
        if offset + ITEMS_PER_PAGE < total:
            nav.append({"text": "بعدی ➡️", "callback_data": f"adm:ulist:{offset + ITEMS_PER_PAGE}"})
        if nav:
            buttons.append(nav)
        buttons.append([{"text": "🔍 جستجو", "callback_data": "adm:users"}, {"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(
            chat_id,
            f"👥 <b>کاربران</b> (آخرین فعالیت — {offset + 1} تا {min(offset + ITEMS_PER_PAGE, total)} از {total:,})",
            ikb(buttons),
        )

    async def _user_card(self, chat_id: int, target: int, role: str) -> None:
        user = await self.db.get_user(target)
        if user is None:
            await self._send(chat_id, "کاربر پیدا نشد.")
            return
        status = await self.quota.status(target)
        target_role = await self.role_for(target)
        lines = [
            f"👤 <b>کاربر <code>{target}</code></b>\n",
            f"نام: {esc(user['first_name'], 40) or '—'}",
            f"نام کاربری: {('@' + esc(user['username'], 32)) if user['username'] else '—'}",
            f"نقش: {ROLE_LABELS.get(target_role, 'کاربر عادی') if target_role else 'کاربر عادی'}",
            f"وضعیت: {'⛔️ مسدود' if user['banned_at'] else '✅ فعال'}",
            f"💎 پریمیوم: {'فعال تا ' + format_tehran(user['premium_until']) if status['premium'] else 'ندارد'}",
            f"📦 ترافیک امروز پریمیوم: {format_bytes(status['premium_daily_used'])} از {int(user['premium_daily_mb']):,} مگابایت",
            f"🔎 جستجوی امروز: {status['search_used']} از {status['search_limit']}",
            f"🎁 ترافیک هدیه: {format_bytes(user['traffic_bytes'])}",
            f"🗓 عضویت: {format_tehran(user['created_at'])} • آخرین فعالیت: {format_tehran(user['last_seen_at'])}",
        ]
        rows: list[list[dict[str, Any] | None]] = []
        if role != "support":
            rows.append([
                {"text": "🧰 مدیریت کاربر", "callback_data": f"adm:uacts:{target}"},
                {"text": "🔄 بروزرسانی", "callback_data": f"adm:u:{target}"},
            ])
        rows.append([{"text": "🔙 کاربران", "callback_data": "adm:ulist:0"}, {"text": "🏠 پنل", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    async def _user_actions(self, chat_id: int, target: int, role: str) -> None:
        user = await self.db.get_user(target)
        if user is None:
            await self._send(chat_id, "کاربر پیدا نشد.")
            return
        banned = bool(user["banned_at"])
        rows: list[list[dict[str, Any] | None]] = [
            [
                {"text": "✅ رفع مسدودی" if banned else "⛔️ مسدود کردن", "callback_data": f"adm:{'uunban' if banned else 'uban'}:{target}"},
                {"text": "💎 اعطای اشتراک", "callback_data": f"adm:ugrant:{target}"},
            ],
            [
                {"text": "🚫 لغو اشتراک", "callback_data": f"adm:urevoke:{target}"},
                {"text": "🔄 ریست سهمیه", "callback_data": f"adm:ureset:{target}"},
            ],
            [
                {"text": "📦 تنظیم ترافیک هدیه", "callback_data": f"adm:utraffic:{target}"},
            ],
        ]
        if role == "owner":
            rows.append([{"text": "👮 نقش‌های مدیریتی", "callback_data": f"adm:uroles:{target}"}])
        rows.append([{"text": "🔙 کارت کاربر", "callback_data": f"adm:u:{target}"}, {"text": "🏠 پنل", "callback_data": "adm:home"}])
        await self._send(
            chat_id,
            f"🧰 <b>مدیریت کاربر <code>{target}</code></b>\n\nعملیات موردنظر را انتخاب کنید. همه تغییرات در لاگ ثبت می‌شود.",
            ikb(rows),
        )

    async def _user_quick_action(self, action: str, target: int, actor: int, chat_id: int) -> None:
        user = await self.db.get_user(target)
        if user is None:
            await self._send(chat_id, "کاربر پیدا نشد.")
            return
        if action == "uban":
            await self.db.execute("UPDATE users SET banned_at=? WHERE id=?", (iso(), target))
            message = f"⛔️ کاربر <code>{target}</code> مسدود شد."
        elif action == "uunban":
            await self.db.execute("UPDATE users SET banned_at=NULL WHERE id=?", (target,))
            message = f"✅ مسدودی کاربر <code>{target}</code> برداشته شد."
        elif action == "urevoke":
            await self.quota.revoke_premium(target)
            message = f"🚫 اشتراک پریمیوم کاربر <code>{target}</code> لغو شد."
        else:
            await self.quota.reset_quota(target)
            message = f"🔄 سهمیه‌های کاربر <code>{target}</code> بازنشانی شد."
        await self.db.audit(actor, f"admin.user.{action[1:]}", str(target))
        await self._send(chat_id, message)
        await self._user_card(chat_id, target, await self.role_for(actor) or "admin")

    async def _user_roles_menu(self, chat_id: int, target: int) -> None:
        if target in self.config.owners:
            await self._send(chat_id, "نقش مالکان از طریق OWNER_IDS تعیین می‌شود و قابل تغییر نیست.")
            return
        current = await self.role_for(target)
        rows = [
            [
                {"text": "مدیر", "callback_data": f"adm:asetrole:{target}:admin"},
                {"text": "پشتیبان", "callback_data": f"adm:asetrole:{target}:support"},
            ],
            [{"text": "🗑 حذف دسترسی", "callback_data": f"adm:arm:{target}"}],
            [{"text": "🔙 کارت کاربر", "callback_data": f"adm:u:{target}"}],
        ]
        await self._send(
            chat_id,
            f"👮 <b>نقش‌های مدیریتی کاربر <code>{target}</code></b>\nنقش فعلی: {ROLE_LABELS.get(current or '', 'کاربر عادی')}",
            ikb(rows),
        )

    async def _set_user_role(self, target: int, new_role: str, actor: int, chat_id: int) -> None:
        if new_role not in {"admin", "support"}:
            await self._send(chat_id, "نقش نامعتبر است.")
            return
        if target in self.config.owners:
            await self._send(chat_id, "نقش مالکان از طریق OWNER_IDS تعیین می‌شود و قابل تغییر نیست.")
            return
        await self.db.execute(
            "INSERT INTO admin_members(user_id, role, granted_by, created_at) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET role=excluded.role, granted_by=excluded.granted_by",
            (target, new_role, actor, iso()),
        )
        await self.db.audit(actor, "admin.role.set", str(target), role=new_role)
        await self._send(chat_id, f"✅ نقش کاربر <code>{target}</code> به «{ROLE_LABELS[new_role]}» تغییر کرد.")
        await self._user_card(chat_id, target, "owner")

    async def _session_grant(self, user_id: int, chat_id: int, payload: dict[str, Any], text: str) -> None:
        target = int(payload.get("user_id") or 0)
        parts = normalize_digits(text).replace(",", " ").split()
        if not target or not parts or not parts[0].isdigit():
            await self._send(chat_id, "⚠️ قالب نامعتبر است. مثال: <code>30 2000</code>")
            return
        days = int(parts[0])
        traffic = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 2000
        if not (1 <= days <= 3650) or not (1 <= traffic <= 10_000_000):
            await self._send(chat_id, "⚠️ تعداد روز باید ۱ تا ۳۶۵۰ و ترافیک معتبر باشد.")
            return
        ref = f"admin:{target}:{int(time.time() * 1000)}:{secrets.token_hex(2)}"
        ends = await self.quota.grant_premium(target, days=days, source="admin", reference=ref, traffic_mb=traffic)
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.user.grant", str(target), days=days, traffic_mb=traffic, ends_at=ends)
        await self._send(chat_id, f"✅ اشتراک پریمیوم برای <code>{target}</code> فعال شد ({days} روز، ترافیک روزانه {traffic:,} مگابایت، تا {format_tehran(ends)}).")
        try:
            await self.delivery.send_text(
                target,
                "🎁 <b>اشتراک پریمیوم شما فعال شد!</b>\n\n"
                f"📅 مدت: {days} روز\n📦 ترافیک روزانه: {traffic:,} مگابایت\n⏳ اعتبار تا: {format_tehran(ends)}\n\n"
                "اکنون می‌توانید از دانلود ویدیو، فایل، گیت‌هاب و پست‌های تلگرام استفاده کنید.",
            )
        except DeliveryError:
            pass

    async def _session_traffic(self, user_id: int, chat_id: int, payload: dict[str, Any], text: str) -> None:
        target = int(payload.get("user_id") or 0)
        digits = normalize_digits(text).strip()
        if not target or not digits.isdigit() or int(digits) > 10_000_000:
            await self._send(chat_id, "⚠️ مقدار باید عددی نامنفی به مگابایت باشد.")
            return
        mb = int(digits)
        await self.quota.set_traffic_mb(target, mb)
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.user.traffic", str(target), traffic_mb=mb)
        await self._send(chat_id, f"✅ ترافیک هدیه کاربر <code>{target}</code> روی {mb:,} مگابایت تنظیم شد.")

    # --- Plans and coupons ----------------------------------------------
    async def _plans_list(self, chat_id: int) -> None:
        plans = await self.db.fetchall("SELECT * FROM plans ORDER BY sort, id")
        lines = ["💳 <b>طرح‌های اشتراک</b>\n"]
        rows: list[list[dict[str, Any] | None]] = []
        if not plans:
            lines.append("هیچ طرحی ثبت نشده است.")
        for plan in plans:
            state = "✅ فعال" if plan["active"] else "⏸ غیرفعال"
            lines.append(
                f"#{int(plan['id'])} • <b>{esc(plan['title'], 50)}</b> — {state}\n"
                f"   {int(plan['price_irr']):,} ریال • {int(plan['days'])} روز • {int(plan['traffic_mb']):,} مگابایت/روز"
            )
            rows.append([
                {"text": f"✏️ ویرایش #{int(plan['id'])}", "callback_data": f"adm:pedit:{int(plan['id'])}"},
                {"text": "⏸ غیرفعال" if plan["active"] else "▶️ فعال", "callback_data": f"adm:ptoggle:{int(plan['id'])}"},
                {"text": "🗑 حذف", "callback_data": f"adm:pdel:{int(plan['id'])}"},
            ])
        rows.append([{"text": "➕ افزودن طرح", "callback_data": "adm:padd"}])
        rows.append([{"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n\n".join(lines), ikb(rows))

    @staticmethod
    def _parse_plan(text: str) -> tuple[str, int, int, int] | None:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) != 4:
            return None
        title = parts[0]
        price_s, days_s, traffic_s = normalize_digits(parts[1]), normalize_digits(parts[2]), normalize_digits(parts[3])
        if not title or len(title) > 80 or not (price_s.isdigit() and days_s.isdigit() and traffic_s.isdigit()):
            return None
        price, days, traffic = int(price_s), int(days_s), int(traffic_s)
        if not (1 <= price <= 10**12) or not (1 <= days <= 3650) or not (1 <= traffic <= 10_000_000):
            return None
        return title, price, days, traffic

    async def _session_plan_add(self, user_id: int, chat_id: int, text: str) -> None:
        parsed = self._parse_plan(text)
        if parsed is None:
            await self._send(chat_id, "⚠️ قالب نامعتبر است. مثال: <code>اشتراک ۳۰ روزه | 100000 | 30 | 2000</code>")
            return
        title, price, days, traffic = parsed
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "INSERT INTO plans(title, price_irr, days, traffic_mb, active, sort) VALUES(?, ?, ?, ?, 1, 0)",
                (title, price, days, traffic),
            )
            new_id = int(cursor.lastrowid or 0)
            await cursor.close()
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.plan.add", str(new_id), title=title, price=price, days=days, traffic_mb=traffic)
        await self._send(chat_id, f"✅ طرح «{esc(title, 50)}» اضافه شد.")
        await self._plans_list(chat_id)

    async def _session_plan_edit(self, user_id: int, chat_id: int, payload: dict[str, Any], text: str) -> None:
        plan_id = int(payload.get("id") or 0)
        parsed = self._parse_plan(text)
        if parsed is None:
            await self._send(chat_id, "⚠️ قالب نامعتبر است. مثال: <code>عنوان | 100000 | 30 | 2000</code>")
            return
        title, price, days, traffic = parsed
        await self.db.execute(
            "UPDATE plans SET title=?, price_irr=?, days=?, traffic_mb=? WHERE id=?",
            (title, price, days, traffic, plan_id),
        )
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.plan.edit", str(plan_id), title=title, price=price, days=days, traffic_mb=traffic)
        await self._send(chat_id, f"✅ طرح #{plan_id} به‌روزرسانی شد.")
        await self._plans_list(chat_id)

    async def _coupons_list(self, chat_id: int) -> None:
        coupons = await self.db.fetchall("SELECT * FROM coupons ORDER BY created_at DESC LIMIT 15")
        lines = ["🏷 <b>کدهای تخفیف</b>\n"]
        rows: list[list[dict[str, Any] | None]] = []
        if not coupons:
            lines.append("هیچ کد تخفیفی ثبت نشده است.")
        for coupon in coupons:
            state = "✅ فعال" if coupon["active"] else "⏸ غیرفعال"
            exp = format_tehran(coupon["expires_at"]) if coupon["expires_at"] else "بدون انقضا"
            lines.append(
                f"<code>{esc(coupon['code'], 24)}</code> • {int(coupon['percent'])}٪ • {state}\n"
                f"   استفاده: {int(coupon['used'])}/{int(coupon['max_uses'])} • انقضا: {exp}"
            )
            rows.append([
                {"text": f"⏸ غیرفعال {coupon['code']}" if coupon["active"] else f"▶️ فعال {coupon['code']}",
                 "callback_data": f"adm:ctoggle:{coupon['code']}"},
                {"text": f"🗑 حذف {coupon['code']}", "callback_data": f"adm:cdel:{coupon['code']}"},
            ])
        rows.append([{"text": "➕ افزودن کد", "callback_data": "adm:cadd"}])
        rows.append([{"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n\n".join(lines), ikb(rows))

    async def _session_coupon_add(self, user_id: int, chat_id: int, text: str) -> None:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) != 4:
            await self._send(chat_id, "⚠️ قالب نامعتبر است. مثال: <code>OFF20 | 20 | 50 | 30</code>")
            return
        code = normalize_code(parts[0])
        percent_s, uses_s, days_s = normalize_digits(parts[1]), normalize_digits(parts[2]), normalize_digits(parts[3])
        if not code or not (percent_s.isdigit() and uses_s.isdigit() and days_s.isdigit()):
            await self._send(chat_id, "⚠️ کد باید ۳ تا ۲۴ نویسه انگلیسی/عدد باشد و درصد/ظرفیت/روز عددی باشند.")
            return
        percent, uses, exp_days = int(percent_s), int(uses_s), int(days_s)
        if not (1 <= percent <= 100) or not (1 <= uses <= 1_000_000) or not (0 <= exp_days <= 3650):
            await self._send(chat_id, "⚠️ مقادیر خارج از محدوده مجاز است.")
            return
        expires_at = iso(now_utc() + timedelta(days=exp_days)) if exp_days > 0 else None
        try:
            await self.quota.create_coupon(code, percent, uses, expires_at)
        except sqlite3.IntegrityError:
            await self._send(chat_id, "⚠️ این کد تخفیف از قبل وجود دارد.")
            return
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.coupon.add", code, percent=percent, max_uses=uses, expires_at=expires_at)
        await self._send(chat_id, f"✅ کد تخفیف <code>{code}</code> ساخته شد.")
        await self._coupons_list(chat_id)

    # --- Settings --------------------------------------------------------
    async def _settings_page(self, chat_id: int, page: int) -> None:
        total = len(SETTING_ORDER)
        pages = (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
        page = max(0, min(page, pages - 1))
        keys = SETTING_ORDER[page * ITEMS_PER_PAGE:(page + 1) * ITEMS_PER_PAGE]
        lines = [f"⚙️ <b>تنظیمات</b> — صفحه {page + 1} از {pages}\n"]
        rows: list[list[dict[str, Any] | None]] = []
        for key in keys:
            value = await self.db.get_setting(key)
            shown = ("✅ فعال" if value else "❌ غیرفعال") if isinstance(value, bool) else str(value)
            lines.append(f"• <b>{esc(SETTING_LABELS.get(key, key), 50)}</b>\n   <code>{esc(key, 36)}</code> = <code>{esc(shown, 40)}</code>")
            rows.append([{"text": f"✏️ {SETTING_LABELS.get(key, key)}"[:60], "callback_data": f"adm:edit:{key}"}])
        nav: list[dict[str, Any] | None] = []
        if page > 0:
            nav.append({"text": "⬅️ قبلی", "callback_data": f"adm:setpg:{page - 1}"})
        if page < pages - 1:
            nav.append({"text": "بعدی ➡️", "callback_data": f"adm:setpg:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append([{"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    @staticmethod
    def _parse_setting(key: str, text: str) -> tuple[Any, str | None]:
        default = SETTING_DEFAULTS[key]
        raw = text.strip()
        if isinstance(default, bool):
            lowered = raw.lower()
            if lowered in {"true", "1", "on", "yes", "y", "بله", "روشن", "فعال"}:
                return True, None
            if lowered in {"false", "0", "off", "no", "n", "خیر", "خاموش", "غیرفعال"}:
                return False, None
            return None, "مقدار باید بله/خیر یا true/false باشد."
        if isinstance(default, int):
            digits = normalize_digits(raw).replace(",", "").replace("_", "")
            if not digits.isdigit():
                return None, "مقدار باید عدد صحیح نامنفی باشد."
            value = int(digits)
            low, high = SETTING_BOUNDS.get(key, (0, 10**12))
            if not (low <= value <= high):
                return None, f"مقدار باید بین {low:,} و {high:,} باشد."
            return value, None
        if key == "allowed_qualities":
            parts = [normalize_digits(p.strip()) for p in raw.replace("،", ",").split(",") if p.strip()]
            if not parts or any(p not in QUALITY_CHOICES for p in parts):
                return None, "کیفیت‌ها را با کاما و از مقادیر مجاز وارد کنید: 144,240,360,480,720,1080,1440,2160"
            return ",".join(sorted(set(parts), key=int)), None
        if len(raw) > 500:
            return None, "مقدار بیش از حد طولانی است."
        return raw, None

    async def _session_setting(self, user_id: int, chat_id: int, payload: dict[str, Any], text: str) -> None:
        key = str(payload.get("key") or "")
        if key not in SETTING_DEFAULTS:
            await self.db.clear_session(user_id, chat_id)
            await self._send(chat_id, "تنظیم ناشناخته.")
            return
        value, error = self._parse_setting(key, text)
        if error:
            await self._send(chat_id, f"⚠️ {error}")
            return
        await self.db.set_setting(key, value)
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.setting", key, value=value)
        note = "\n\nℹ️ تغییر تعداد پردازشگرها بعد از راه‌اندازی مجدد ربات اعمال کامل می‌شود." if key in {"metadata_workers", "download_workers"} else ""
        await self._send(chat_id, f"✅ تنظیم <code>{esc(key, 40)}</code> ذخیره شد.{note}")
        await self._settings_page(chat_id, 0)

    # --- Channels --------------------------------------------------------
    async def _channels_list(self, chat_id: int) -> None:
        channels = await self.db.fetchall("SELECT * FROM channels ORDER BY kind DESC, position, id")
        lines = ["📡 <b>کانال‌ها</b>\n\nکانال‌های <code>featured</code> در بخش پیشنهادی نمایش داده می‌شوند و عضویت در کانال‌های <code>mandatory</code> اجباری است.\n"]
        rows: list[list[dict[str, Any] | None]] = []
        if not channels:
            lines.append("هیچ کانالی ثبت نشده است.")
        for channel in channels:
            kind_label = "📌 اجباری" if channel["kind"] == "mandatory" else "⭐️ پیشنهادی"
            state = "✅ فعال" if channel["enabled"] else "⏸ غیرفعال"
            lines.append(f"#{int(channel['id'])} • {kind_label} • <b>{esc(channel['title'], 40)}</b> — {state}\n   <code>{esc(channel['ref'], 50)}</code>")
            rows.append([
                {"text": ("⏸ غیرفعال" if channel["enabled"] else "▶️ فعال") + f" #{int(channel['id'])}",
                 "callback_data": f"adm:chtoggle:{int(channel['id'])}"},
                {"text": f"🗑 حذف #{int(channel['id'])}", "callback_data": f"adm:chdel:{int(channel['id'])}"},
            ])
        rows.append([{"text": "➕ افزودن کانال", "callback_data": "adm:chadd"}])
        rows.append([{"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n\n".join(lines), ikb(rows))

    async def _session_channel_add(self, user_id: int, chat_id: int, text: str) -> None:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 3:
            await self._send(chat_id, "⚠️ قالب نامعتبر است. مثال: <code>featured | عنوان کانال | @username | https://ble.ir/username</code>")
            return
        kind = parts[0].lower()
        title = parts[1]
        ref = parts[2]
        url = parts[3] if len(parts) > 3 and parts[3] else None
        if kind not in {"featured", "mandatory"} or not title or len(title) > 80 or not ref or len(ref) > 100:
            await self._send(chat_id, "⚠️ نوع کانال باید featured یا mandatory باشد و عنوان/شناسه معتبر وارد شود.")
            return
        if url is not None and not safe_url(url):
            await self._send(chat_id, "⚠️ نشانی باید با http:// یا https:// شروع شود.")
            return
        if kind == "mandatory" and not (ref.startswith("@") and len(ref) > 1) and not (ref.lstrip("-").isdigit()):
            await self._send(chat_id, "⚠️ شناسه کانال اجباری باید @username یا شناسه عددی بله باشد.")
            return
        async with self.db.tx() as conn:
            try:
                cursor = await conn.execute(
                    "INSERT INTO channels(kind, title, ref, url, enabled, position) VALUES(?, ?, ?, ?, 1, 0)",
                    (kind, title, ref, url),
                )
            except sqlite3.IntegrityError:
                await self._send(chat_id, "⚠️ این کانال از قبل در همین نوع ثبت شده است.")
                return
            new_id = int(cursor.lastrowid or 0)
            await cursor.close()
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.channel.add", str(new_id), kind=kind, ref=ref)
        self.bot.invalidate_join_cache()
        await self._send(chat_id, f"✅ کانال «{esc(title, 40)}» اضافه شد.")
        await self._channels_list(chat_id)

    # --- Ads -------------------------------------------------------------
    async def _ads_list(self, chat_id: int) -> None:
        ads = await self.db.fetchall("SELECT * FROM ads WHERE archived=0 ORDER BY id DESC LIMIT 10")
        stats = await self.ads.stats()
        lines = [
            "📢 <b>تبلیغات</b>\n\n"
            f"کل: {int(stats.get('total', 0)):,} • فعال: {int(stats.get('active', 0)):,} • نمایش کل: {int(stats.get('impressions', 0)):,}\n"
            "تبلیغ پس از هر تعامل کاربر (حداکثر طبق سقف روزانه) نمایش داده می‌شود.\n"
        ]
        rows: list[list[dict[str, Any] | None]] = []
        if not ads:
            lines.append("هنوز تبلیغی ثبت نشده است.")
        for ad in ads:
            state = "✅ فعال" if ad["active"] else "⏸ غیرفعال"
            btn = f" • دکمه: {esc(ad['button_text'], 25)}" if ad["button_text"] else ""
            lines.append(
                f"#{int(ad['id'])} • {state} • {esc(ad['content_type'], 8)} • مخاطب: {esc(ad['audience'], 8)} • نمایش: {int(ad['impressions']):,}\n"
                f"   {esc(ad['text'], 120)}{btn}"
            )
            rows.append([
                {"text": "⏸ توقف" if ad["active"] else "▶️ فعال‌سازی",
                 "callback_data": f"adm:atoggle:{int(ad['id'])}"},
                {"text": "📦 آرشیو", "callback_data": f"adm:aarchive:{int(ad['id'])}"},
                {"text": "🗑 حذف", "callback_data": f"adm:adel:{int(ad['id'])}"},
            ])
        rows.append([{"text": "➕ تبلیغ جدید", "callback_data": "adm:aadd"}])
        rows.append([{"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        text = "\n".join(lines)
        if len(text) > 3900:
            text = text[:3900] + "…"
        await self._send(chat_id, text, ikb(rows))

    @staticmethod
    def _extract_content(message: dict[str, Any]) -> tuple[str, str, str | None] | None:
        caption = str(message.get("caption") or message.get("text") or "").strip()
        video = message.get("video")
        if isinstance(video, dict) and video.get("file_id"):
            return "video", caption[:3000], str(video["file_id"])
        photo = message.get("photo")
        file_id: str | None = None
        if isinstance(photo, list) and photo:
            last = photo[-1]
            if isinstance(last, dict) and last.get("file_id"):
                file_id = str(last["file_id"])
        elif isinstance(photo, dict) and photo.get("file_id"):
            file_id = str(photo["file_id"])
        if file_id:
            return "photo", caption[:3000], file_id
        if caption:
            return "text", caption[:3000], None
        return None

    async def _session_capture_content(
        self, user_id: int, chat_id: int, session: dict[str, Any], message: dict[str, Any]
    ) -> None:
        content = self._extract_content(message)
        if content is None:
            await self._send(chat_id, "⚠️ لطفاً متن یا عکس/ویدیو (در صورت نیاز با کپشن) بفرستید.")
            return
        content_type, text, file_id = content
        action = str(session["action"])
        if action == "adm_ad_content":
            await self.db.set_session(
                user_id, chat_id, "adm_ad_meta",
                {"content_type": content_type, "text": text, "media_file_id": file_id}, ttl=600,
            )
            preview = f"نوع: {content_type}\nمتن: {esc(text, 150) or '—'}"
            await self._send(
                chat_id,
                "📢 <b>ساخت تبلیغ — مرحله ۲ از ۲</b>\n\n" + preview +
                "\n\nحالا مشخصات را در یک خط و با | بفرستید:\n"
                "<code>audience | frequency | button_text | button_url</code>\n\n"
                "• audience: یکی از <code>all</code>، <code>free</code>، <code>premium</code>\n"
                "• frequency: سقف نمایش روزانه به هر کاربر (۱ تا ۱۰۰)\n"
                "• متن و نشانی دکمه اختیاری است؛ اگر نمی‌خواهید، هر دو را خالی بگذارید.\n"
                "مثال: <code>free | 2 | عضویت در کانال | https://ble.ir/example</code>",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:ads"}]]),
            )
        else:
            await self.db.set_session(
                user_id, chat_id, "adm_bc_aud",
                {"content_type": content_type, "text": text, "media_file_id": file_id}, ttl=600,
            )
            preview = f"نوع: {content_type}\nمتن: {esc(text, 150) or '—'}"
            keyboard = ikb([
                [{"text": "👥 همه کاربران", "callback_data": "adm:bcaud:all"}],
                [{"text": "🆓 کاربران رایگان", "callback_data": "adm:bcaud:free"}, {"text": "💎 کاربران پریمیوم", "callback_data": "adm:bcaud:premium"}],
                [{"text": "❌ انصراف", "callback_data": "adm:bcasts"}],
            ])
            await self._send(chat_id, "📣 <b>ارسال گروهی — مرحله ۲ از ۲</b>\n\n" + preview + "\n\nمخاطب را انتخاب کنید:", keyboard)

    async def _session_ad_meta(self, user_id: int, chat_id: int, payload: dict[str, Any], text: str) -> None:
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 2:
            await self._send(chat_id, "⚠️ قالب نامعتبر است. مثال: <code>free | 2 | عضویت | https://ble.ir/example</code>")
            return
        audience = parts[0].lower()
        freq_s = normalize_digits(parts[1])
        button_text = parts[2] if len(parts) > 2 else ""
        button_url = parts[3] if len(parts) > 3 else ""
        if audience not in {"all", "free", "premium"}:
            await self._send(chat_id, "⚠️ مخاطب باید all، free یا premium باشد.")
            return
        if not freq_s.isdigit() or not (1 <= int(freq_s) <= 100):
            await self._send(chat_id, "⚠️ سقف نمایش روزانه باید عددی بین ۱ تا ۱۰۰ باشد.")
            return
        if button_text or button_url:
            if not button_text or not button_url:
                await self._send(chat_id, "⚠️ متن و نشانی دکمه باید هر دو وارد شوند یا هر دو خالی باشند.")
                return
            if not safe_url(button_url) or len(button_text) > 60:
                await self._send(chat_id, "⚠️ نشانی دکمه باید http/https معتبر و متن دکمه حداکثر ۶۰ نویسه باشد.")
                return
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "INSERT INTO ads(created_by, content_type, text, media_file_id, button_text, button_url, audience, active, "
                "archived, frequency_per_day, impressions, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, 1, 0, ?, 0, ?)",
                (
                    user_id,
                    str(payload.get("content_type") or "text"),
                    str(payload.get("text") or ""),
                    payload.get("media_file_id"),
                    button_text or None,
                    button_url or None,
                    audience,
                    int(freq_s),
                    iso(),
                ),
            )
            new_id = int(cursor.lastrowid or 0)
            await cursor.close()
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.ad.create", str(new_id), audience=audience, frequency=int(freq_s))
        await self._send(chat_id, f"✅ تبلیغ #{new_id} ساخته و فعال شد.")
        await self._ads_list(chat_id)

    # --- Broadcasts ------------------------------------------------------
    async def _broadcasts_list(self, chat_id: int) -> None:
        rows_db = await self.db.fetchall("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 8")
        lines = ["📣 <b>ارسال گروهی</b>\n\nارسال‌ها به‌صورت دسته‌ای و قابل توقف/ادامه انجام می‌شوند.\n"]
        buttons: list[list[dict[str, Any] | None]] = []
        if not rows_db:
            lines.append("هنوز ارسال گروهی انجام نشده است.")
        for row in rows_db:
            counts = await self.broadcasts.counts(int(row["id"]))
            status_fa = {
                "queued": "در صف", "running": "در حال ارسال", "paused": "متوقف",
                "done": "تمام‌شده", "cancelled": "لغوشده",
            }.get(str(row["status"]), str(row["status"]))
            lines.append(
                f"#{int(row['id'])} • <b>{status_fa}</b> • مخاطب: {esc(row['audience'], 8)} • {esc(row['content_type'], 8)}\n"
                f"   ✅ {counts['sent']:,} • ⏳ {counts['pending']:,} • ❌ {counts['failed']:,} • {esc(row['text'], 60) or '—'}"
            )
            buttons.append([{"text": f"📄 جزئیات #{int(row['id'])}", "callback_data": f"adm:bview:{int(row['id'])}"}])
        buttons.append([{"text": "➕ ارسال گروهی جدید", "callback_data": "adm:badd"}])
        buttons.append([{"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n\n".join(lines), ikb(buttons))

    # --- Tickets ---------------------------------------------------------
    async def _tickets_list(self, chat_id: int, offset: int) -> None:
        rows = await self.db.fetchall(
            "SELECT t.*, u.first_name AS user_name, u.username AS user_username FROM tickets t "
            "LEFT JOIN users u ON u.id=t.user_id WHERE t.status='open' ORDER BY t.updated_at DESC LIMIT ? OFFSET ?",
            (ITEMS_PER_PAGE, max(0, offset)),
        )
        total_row = await self.db.fetchone("SELECT COUNT(*) AS n FROM tickets WHERE status='open'")
        total = int(total_row["n"]) if total_row else 0
        closed_row = await self.db.fetchone("SELECT COUNT(*) AS n FROM tickets WHERE status='closed'")
        closed = int(closed_row["n"]) if closed_row else 0
        buttons = []
        for row in rows:
            name = row["user_name"] or row["user_username"] or str(row["user_id"])
            label = f"🎫 #{int(row['id'])} • {name} • {format_tehran(row['updated_at'])}"
            buttons.append([{"text": label[:60], "callback_data": f"adm:tview:{int(row['id'])}"}])
        nav: list[dict[str, Any] | None] = []
        if offset > 0:
            nav.append({"text": "⬅️ قبلی", "callback_data": f"adm:tickets:{max(0, offset - ITEMS_PER_PAGE)}"})
        if offset + ITEMS_PER_PAGE < total:
            nav.append({"text": "بعدی ➡️", "callback_data": f"adm:tickets:{offset + ITEMS_PER_PAGE}"})
        if nav:
            buttons.append(nav)
        buttons.append([{"text": "🔄 بروزرسانی", "callback_data": f"adm:tickets:{max(0, offset)}"}, {"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        if not rows:
            await self._send(chat_id, f"🎫 تیکت بازی وجود ندارد. (بسته‌شده: {closed:,})", ikb(buttons))
            return
        await self._send(
            chat_id,
            f"🎫 <b>تیکت‌های باز</b> ({total:,} تیکت باز • {closed:,} بسته) — صفحه {offset // ITEMS_PER_PAGE + 1}",
            ikb(buttons),
        )

    async def _ticket_view(self, chat_id: int, ticket_id: int, role: str) -> None:
        ticket = await self.db.fetchone("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        if ticket is None:
            await self._send(chat_id, "تیکت پیدا نشد.")
            return
        user = await self.db.get_user(int(ticket["user_id"]))
        messages = await self.db.fetchall(
            "SELECT * FROM ticket_messages WHERE ticket_id=? ORDER BY id DESC LIMIT 12", (ticket_id,)
        )
        messages.reverse()
        uname = (user or {}).get("first_name") or (user or {}).get("username") or ""
        lines = [
            f"🎫 <b>تیکت #{ticket_id}</b> — {'باز 🟢' if ticket['status'] == 'open' else 'بسته ⚪️'}\n"
            f"👤 کاربر: <code>{int(ticket['user_id'])}</code> {esc(uname, 40)}\n"
        ]
        for entry in messages:
            who = "👤 کاربر" if entry["sender_role"] == "user" else "🛠 پشتیبانی"
            lines.append(f"<b>{who}</b> • {format_tehran(entry['created_at'])}\n{esc(entry['text'], 1200)}")
        buttons: list[list[dict[str, Any] | None]] = []
        if ticket["status"] == "open":
            row: list[dict[str, Any] | None] = [{"text": "✍️ پاسخ", "callback_data": f"adm:treply:{ticket_id}"}]
            if role != "support":
                row.append({"text": "🔒 بستن تیکت", "callback_data": f"adm:tclose:{ticket_id}"})
            buttons.append(row)
        buttons.append([{"text": "🔙 تیکت‌ها", "callback_data": "adm:tickets"}, {"text": "🏠 پنل", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n\n".join(lines), ikb(buttons))

    async def _session_ticket_reply(self, user_id: int, chat_id: int, payload: dict[str, Any], text: str) -> None:
        ticket_id = int(payload.get("ticket_id") or 0)
        ticket = await self.db.fetchone("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        if ticket is None or ticket["status"] != "open":
            await self.db.clear_session(user_id, chat_id)
            await self._send(chat_id, "تیکت پیدا نشد یا بسته است.")
            return
        now = iso()
        async with self.db.tx() as conn:
            await conn.execute(
                "INSERT INTO ticket_messages(ticket_id, sender_role, sender_id, text, created_at) VALUES(?, 'admin', ?, ?, ?)",
                (ticket_id, user_id, text[:3000], now),
            )
            await conn.execute("UPDATE tickets SET updated_at=? WHERE id=?", (now, ticket_id))
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.ticket.reply", str(ticket_id))
        try:
            await self.delivery.send_text(
                int(ticket["user_id"]),
                f"📬 <b>پاسخ پشتیبانی — تیکت #{ticket_id}</b>\n\n{esc(text, 3000)}",
                ikb([[{"text": "🎫 مشاهده تیکت", "callback_data": f"ticket:view:{ticket_id}"}]]),
            )
            notified = "پاسخ برای کاربر ارسال شد."
        except DeliveryError:
            notified = "⚠️ ارسال پاسخ به کاربر ناموفق بود (شاید ربات را مسدود کرده باشد)."
        await self._send(chat_id, f"✅ پاسخ ثبت شد. {notified}")
        await self._ticket_view(chat_id, ticket_id, await self.role_for(user_id) or "admin")

    # --- Jobs ------------------------------------------------------------
    async def _jobs_list(self, chat_id: int) -> None:
        jobs = await self.db.fetchall("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 10")
        lines = ["🧵 <b>آخرین کارها</b>\n"]
        buttons: list[list[dict[str, Any] | None]] = []
        if not jobs:
            lines.append("کاری ثبت نشده است.")
        for job in jobs:
            lines.append(
                f"<code>{esc(job['id'][:8], 12)}</code> • {esc(job['kind'], 24)} • {esc(job['status'], 12)} "
                f"(تلاش {int(job['attempts'])}/{int(job['max_attempts'])}) • {esc(job['lane'], 10)}\n"
                f"   کاربر <code>{int(job['user_id'])}</code> • {_ts(job['created_at'])}"
                + (f"\n   ⚠️ {esc(job['error'], 80)}" if job["error"] else "")
            )
            if job["status"] in {"queued", "running"}:
                buttons.append([{"text": f"⏹ لغو {str(job['id'])[:8]} ({job['kind']})"[:60], "callback_data": f"adm:jcancel:{job['id']}"}])
        buttons.append([{"text": "🔄 بروزرسانی", "callback_data": "adm:jobs"}, {"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(buttons))

    # --- Orders ----------------------------------------------------------
    async def _orders_list(self, chat_id: int) -> None:
        orders = await self.db.fetchall("SELECT * FROM orders ORDER BY created_at DESC LIMIT 8")
        lines = ["🧾 <b>آخرین سفارش‌ها</b>\n"]
        buttons: list[list[dict[str, Any] | None]] = []
        if not orders:
            lines.append("سفارشی ثبت نشده است.")
        for order in orders:
            lines.append(
                f"<code>{esc(order['id'], 20)}</code> • {esc(order['status'], 10)} • {int(order['amount_irr']):,} ریال\n"
                f"   کاربر <code>{int(order['user_id'])}</code> • {esc(order['plan_title'], 40)} • {format_tehran(order['created_at'])}"
            )
            buttons.append([{"text": f"🧾 سفارش {str(order['id'])[:10]} — {order['status']}", "callback_data": f"adm:oview:{order['id']}"}])
        buttons.append([{"text": "🔄 بروزرسانی", "callback_data": "adm:orders"}, {"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(buttons))

    async def _order_view(self, chat_id: int, order_id: str, role: str) -> None:
        order = await self.quota.get_order(order_id)
        if order is None:
            await self._send(chat_id, "سفارش پیدا نشد.")
            return
        text = (
            f"🧾 <b>سفارش <code>{esc(order['id'], 24)}</code></b>\n\n"
            f"👤 کاربر: <code>{int(order['user_id'])}</code>\n"
            f"💎 طرح: {esc(order['plan_title'], 60)} ({int(order['days'])} روز، {int(order['traffic_mb']):,} مگابایت/روز)\n"
            f"💰 مبلغ: {int(order['amount_irr']):,} {esc(order['currency'], 8)}\n"
            f"وضعیت: <b>{esc(order['status'], 12)}</b>\n"
            f"🏷 کد تخفیف: {esc(order.get('coupon_code'), 24) or '—'}\n"
            f"🆔 تراکنش پیش‌پرداخت: <code>{esc(order.get('precheckout_tx_id'), 40) or '—'}</code>\n"
            f"🔑 شارژ پرداخت: <code>{esc(order.get('telegram_charge_id'), 40) or '—'}</code>\n"
            f"🕒 ساخته‌شده: {format_tehran(order['created_at'])}\n"
            f"🕒 پرداخت: {format_tehran(order.get('paid_at'))}"
        )
        buttons: list[list[dict[str, Any] | None]] = []
        if order["status"] == "pending" and role != "support":
            buttons.append([{"text": "🔎 استعلام از بله", "callback_data": f"adm:orecon:{order['id']}"}])
            buttons.append([{"text": "✅ تأیید دستی پرداخت", "callback_data": f"adm:omanual:{order['id']}"}])
        buttons.append([{"text": "🔙 سفارش‌ها", "callback_data": "adm:orders"}, {"text": "🏠 پنل", "callback_data": "adm:home"}])
        warn = "\n\n⚠️ «تأیید دستی» فقط وقتی استفاده شود که پرداخت واقعی کاربر بررسی شده است." if order["status"] == "pending" else ""
        await self._send(chat_id, text + warn, ikb(buttons))

    async def _run_reconcile(self, chat_id: int, order_id: str, actor_id: int) -> None:
        try:
            result = await self.payments.reconcile_order(order_id, actor_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("reconcile failed")
            result = f"⚠️ خطا در استعلام: {exc}"
        await self._send(chat_id, f"🔎 نتیجه استعلام سفارش <code>{esc(order_id, 24)}</code>:\n{esc(result, 600)}")

    async def _run_manual(self, chat_id: int, order_id: str, actor_id: int) -> None:
        try:
            result = await self.payments.manual_activate(order_id, actor_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("manual activation failed")
            result = f"⚠️ خطا در فعال‌سازی دستی: {exc}"
        await self._send(chat_id, f"✅ نتیجه فعال‌سازی دستی سفارش <code>{esc(order_id, 24)}</code>:\n{esc(result, 600)}")

    # --- Audit -----------------------------------------------------------
    async def _audit_list(self, chat_id: int, offset: int) -> None:
        rows = await self.db.fetchall(
            "SELECT * FROM audit ORDER BY id DESC LIMIT ? OFFSET ?", (ITEMS_PER_PAGE, max(0, offset))
        )
        total_row = await self.db.fetchone("SELECT COUNT(*) AS n FROM audit")
        total = int(total_row["n"]) if total_row else 0
        lines = ["🗂 <b>لاگ رویدادها</b>\n"]
        for row in rows:
            details = str(row["details"] or "")
            if len(details) > 160:
                details = details[:160] + "…"
            lines.append(
                f"#{int(row['id'])} • <code>{esc(row['action'], 40)}</code> • هدف: {esc(row['target'], 30) or '—'}\n"
                f"   👤 <code>{int(row['actor_id'])}</code> • {format_tehran(row['created_at'])}\n"
                f"   <code>{esc(details, 180)}</code>"
            )
        if not rows:
            lines.append("رویدادی ثبت نشده است.")
        nav: list[dict[str, Any] | None] = []
        if offset > 0:
            nav.append({"text": "⬅️ جدیدتر", "callback_data": f"adm:audit:{max(0, offset - ITEMS_PER_PAGE)}"})
        if offset + ITEMS_PER_PAGE < total:
            nav.append({"text": "قدیمی‌تر ➡️", "callback_data": f"adm:audit:{offset + ITEMS_PER_PAGE}"})
        buttons: list[list[dict[str, Any] | None]] = [nav] if nav else []
        buttons.append([{"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(buttons))

    # --- Backup ----------------------------------------------------------
    async def _backup_panel(self, chat_id: int) -> None:
        configured = self.backups.configured
        last_name = await self.db.meta_get("last_backup_name") or "—"
        last_at = await self.db.meta_get("last_backup_at") or "—"
        lines = [
            "💾 <b>پشتیبان‌گیری پایگاه داده</b>\n\n"
            f"وضعیت: {'✅ پیکربندی‌شده' if configured else '⚠️ پیکربندی نشده'}\n"
        ]
        if configured:
            lines.append(
                f"مخزن: <code>{esc(self.config.backup_repository, 60)}</code>\n"
                f"شاخه: <code>{esc(self.config.backup_branch, 30)}</code>\n"
                f"آخرین پشتیبان: <code>{esc(last_name, 60)}</code> ({format_tehran(last_at)})\n"
                f"آخرین موفقیت (این اجرا): {format_tehran(self.backups.last_success_at)}\n"
                f"آخرین خطا: {esc(self.backups.last_error, 200) or '—'}\n"
                f"بازگردانی در انتظار: {'بله' if self.backups.restore_requested else 'خیر'}"
            )
        lines.append("\n🔐 پشتیبان‌ها رمزنگاری‌شده در شاخه جداگانه مخزن نگهداری می‌شوند.")
        history = await self.backups.history(limit=4)
        if history:
            lines.append("\n🕘 <b>تاریخچه اخیر:</b>")
            for entry in history:
                lines.append(
                    f"• {esc(entry.get('status'), 12)} • <code>{esc(entry.get('name'), 48)}</code> • {format_tehran(entry.get('created_at'))}"
                    + (f" • {esc(entry.get('error'), 60)}" if entry.get("error") else "")
                )
        rows: list[list[dict[str, Any] | None]] = []
        if configured:
            rows.append([
                {"text": "⏳ پشتیبان‌گیری اکنون", "callback_data": "adm:bnow"},
                {"text": "📋 لیست نسخه‌ها", "callback_data": "adm:bsnaps"},
            ])
        rows.append([{"text": "🔄 بروزرسانی", "callback_data": "adm:backup"}, {"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(rows))

    async def _run_backup_now(self, chat_id: int, actor_id: int) -> None:
        try:
            info = await self.backups.backup_now(reason="admin")
            await self.db.audit(actor_id, "admin.backup.now", str(info.get("name")), size=info.get("size"))
            await self._send(
                chat_id,
                f"✅ پشتیبان با موفقیت ساخته شد.\nنام: <code>{esc(info.get('name'), 70)}</code>\nحجم: {format_bytes(info.get('size'))}",
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("manual backup failed")
            await self._send(chat_id, f"⚠️ پشتیبان‌گیری ناموفق بود:\n{esc(exc, 400)}")

    async def _backup_snapshots(self, chat_id: int, user_id: int, role: str) -> None:
        try:
            snapshots = await self.backups.list_snapshots(limit=8)
        except Exception as exc:  # noqa: BLE001
            await self._send(chat_id, f"⚠️ دریافت لیست نسخه‌ها ناموفق بود:\n{esc(exc, 300)}")
            return
        if not snapshots:
            await self._send(chat_id, "هیچ نسخه پشتیبانی در مخزن پیدا نشد.", ikb([[{"text": "🔙 بازگشت", "callback_data": "adm:backup"}]]))
            return
        lines = ["📋 <b>نسخه‌های پشتیبان موجود در مخزن</b>\n"]
        buttons: list[list[dict[str, Any] | None]] = []
        for index, item in enumerate(snapshots, start=1):
            name = str(item.get("name") or "")
            lines.append(f"{index}. <code>{esc(name, 70)}</code>\n   حجم: {format_bytes(item.get('size'))}")
            if role == "owner":
                token = await self.db.add_choice(user_id, chat_id, "adm_restore", {"name": name}, ttl=900)
                buttons.append([{"text": f"♻️ بازگردانی نسخه {index}", "callback_data": f"c:{token}:r1"}])
        lines.append("\n⚠️ بازگردانی فقط برای مالک ربات ممکن است و نیاز به تأیید نهایی دارد.")
        buttons.append([{"text": "🔙 بازگشت", "callback_data": "adm:backup"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(buttons))

    async def _run_restore(self, chat_id: int, actor_id: int, name: str) -> None:
        try:
            result = await self.backups.restore_snapshot(name)
            await self._send(
                chat_id,
                "✅ نسخه پشتیبان با موفقیت اعتبارسنجی و آماده بازگردانی شد.\n"
                f"نسخه جدید: <code>{esc(result.get('new_name'), 70)}</code>\n\n"
                "ربات هم‌اکنون برای بازگردانی متوقف می‌شود و به‌صورت خودکار با نسخه انتخابی راه‌اندازی مجدد خواهد شد. "
                "این فرآیند ممکن است چند دقیقه طول بکشد.",
            )
            await asyncio.sleep(1.5)
            self.bot.request_restore_shutdown()
        except Exception as exc:  # noqa: BLE001
            log.exception("restore failed")
            await self.db.audit(actor_id, "admin.backup.restore_failed", name, error=str(exc)[:200])
            await self._send(chat_id, f"⚠️ بازگردانی ناموفق بود و ربات متوقف نشد:\n{esc(exc, 400)}")

    # --- Admins ----------------------------------------------------------
    async def _admins_list(self, chat_id: int) -> None:
        rows = await self.db.fetchall("SELECT * FROM admin_members ORDER BY role, user_id")
        lines = ["👮 <b>کادر مدیریت</b>\n"]
        buttons: list[list[dict[str, Any] | None]] = []
        seen: set[int] = set()
        for row in rows:
            uid = int(row["user_id"])
            seen.add(uid)
            lines.append(f"<code>{uid}</code> • {ROLE_LABELS.get(row['role'], row['role'])}")
            if uid not in self.config.owners:
                buttons.append([{"text": f"✏️ نقش {uid}", "callback_data": f"adm:uroles:{uid}"}])
        for owner in sorted(self.config.owners):
            if owner not in seen:
                lines.append(f"<code>{owner}</code> • مالک (از تنظیمات محیطی)")
        buttons.append([{"text": "➕ افزودن عضو", "callback_data": "adm:adminadd"}])
        buttons.append([{"text": "🔙 بازگشت", "callback_data": "adm:home"}])
        await self._send(chat_id, "\n".join(lines), ikb(buttons))

    async def _session_admin_add(self, user_id: int, chat_id: int, text: str) -> None:
        parts = text.replace(",", " ").split()
        if len(parts) != 2:
            await self._send(chat_id, "⚠️ قالب نامعتبر است. مثال: <code>123456789 admin</code>")
            return
        target_s = normalize_digits(parts[0])
        new_role = parts[1].lower()
        if not target_s.isdigit() or int(target_s) <= 0:
            await self._send(chat_id, "⚠️ شناسه کاربر باید عددی باشد.")
            return
        if new_role not in {"admin", "support"}:
            await self._send(chat_id, "⚠️ نقش باید admin یا support باشد.")
            return
        target = int(target_s)
        if target in self.config.owners:
            await self._send(chat_id, "این کاربر از قبل مالک است.")
            return
        await self.db.execute(
            "INSERT INTO admin_members(user_id, role, granted_by, created_at) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET role=excluded.role, granted_by=excluded.granted_by",
            (target, new_role, user_id, iso()),
        )
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.role.add", str(target), role=new_role)
        await self._send(chat_id, f"✅ کاربر <code>{target}</code> با نقش «{ROLE_LABELS[new_role]}» افزوده شد.")
        await self._admins_list(chat_id)

    # --- GitHub repo / Actions / Secrets ---------------------------------
    def _gh_service(self) -> Any | None:
        return self.github

    async def _gh_button(
        self,
        user_id: int,
        chat_id: int,
        text: str,
        payload: dict[str, Any],
        action: str,
        *,
        ttl: float = 3600,
    ) -> dict[str, Any]:
        token = await self.db.add_choice(user_id, chat_id, "adm_gh", payload, ttl=ttl)
        return {"text": _short(text, 60), "callback_data": f"c:{token}:{action}"}

    async def _gh_back_dir_buttons(
        self, user_id: int, chat_id: int, path: str
    ) -> list[list[dict[str, Any] | None]]:
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        label = f"📂 {_short('/' + parent, 30)}" if parent else "🏠 ریشه مخزن"
        dir_btn = await self._gh_button(
            user_id, chat_id, label, {"op": "dir", "path": parent}, "open"
        )
        return [[dir_btn, {"text": "🐙 گیت‌هاب", "callback_data": "adm:gh"}]]

    async def _dispatch_github_callback(
        self, action: str, args: list[str], user_id: int, chat_id: int
    ) -> None:
        page = int(args[0]) if args and args[0].isdigit() else 0
        if action == "gh":
            await self._github_panel(chat_id)
        elif action == "ghrepo":
            await self._gh_show_dir(user_id, chat_id, "", page)
        elif action == "ghws":
            await self._gh_workflows(user_id, chat_id, page)
        elif action == "ghw":
            if not args or not args[0].isdigit():
                await self._send(chat_id, "شناسه workflow نامعتبر است.")
                return
            await self._gh_show_workflow(user_id, chat_id, int(args[0]))
        elif action == "ghsec":
            await self._gh_secrets(user_id, chat_id, page)
        elif action == "ghsecadd":
            await self._gh_start_secret_add(user_id, chat_id)
        else:
            await self._send(chat_id, "عملیات ناشناخته است.")

    async def _github_panel(self, chat_id: int) -> None:
        gh = self._gh_service()
        if gh is None:
            await self._send(
                chat_id,
                "⚠️ سرویس گیت‌هاب در دسترس نیست.",
                ikb([[{"text": "🔙 بازگشت", "callback_data": "adm:home"}]]),
            )
            return
        status = gh.admin_status() if hasattr(gh, "admin_status") else {}
        status = status if isinstance(status, dict) else {}
        repo = str(status.get("repo") or getattr(self.config, "backup_repository", "") or "")
        token_ok = bool(status.get("token"))
        secrets_ok = bool(status.get("secrets_token"))
        lines = [
            "🐙 <b>مدیریت مخزن و اکشن‌های گیت‌هاب</b>\n",
            f"مخزن: <code>{esc(repo, 80) if repo else 'پیکربندی نشده'}</code>",
            f"توکن مدیریت مخزن و اکشن‌ها: {'✅ ثبت شده' if token_ok else '⚠️ ثبت نشده'}",
            f"توکن مدیریت سکرت‌ها: {'✅ ثبت شده' if secrets_ok else '⚠️ ثبت نشده'}",
        ]
        if not repo:
            lines.append("\n⚠️ ابتدا STATE_BACKUP_REPOSITORY را برای مخزن مقصد تنظیم کنید.")
        elif not token_ok:
            lines.append(
                "\nبرای ویرایش فایل‌ها، اجرای workflowها و مدیریت سکرت‌ها، سکرت "
                "<code>BOT_GITHUB_TOKEN</code> را با دسترسی نوشتن مخزن، Actions، Workflows و Secrets تنظیم کنید."
            )
        elif not secrets_ok:
            lines.append("\nمدیریت سکرت‌ها به سکرت <code>BOT_GITHUB_TOKEN</code> با دسترسی Secrets نیاز دارد.")
        rows = [
            [
                {"text": "📦 فایل‌های مخزن", "callback_data": "adm:ghrepo"},
                {"text": "⚙️ اکشن‌ها", "callback_data": "adm:ghws:0"},
            ],
            [{"text": "🔑 سکرت‌ها", "callback_data": "adm:ghsec:0"}],
            [
                {"text": "🔄 بروزرسانی", "callback_data": "adm:gh"},
                {"text": "🔙 بازگشت", "callback_data": "adm:home"},
            ],
        ]
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    async def _gh_show_dir(self, user_id: int, chat_id: int, path: str, page: int = 0) -> None:
        gh = self._gh_service()
        if gh is None:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        safe_path = (path or "").strip("/")
        try:
            entries = await gh.admin_list_dir(safe_path)
        except ServiceError as exc:
            await self._send(
                chat_id,
                f"⚠️ {esc(exc.message, 400)}",
                ikb([[{"text": "🔄 تلاش دوباره", "callback_data": "adm:ghrepo:0"}, {"text": "🔙 بازگشت", "callback_data": "adm:gh"}]]),
            )
            return
        entries = [entry for entry in entries if isinstance(entry, dict) and entry.get("name")]
        total = len(entries)
        pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
        page = max(0, min(page, pages - 1))
        chunk = entries[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]
        display_path = "/" + safe_path if safe_path else "/"
        lines = [
            "📦 <b>فایل‌های مخزن</b>\n",
            f"مسیر: <code>{esc(display_path, 160)}</code>",
            f"تعداد موارد: {total}",
        ]
        if not entries:
            lines.append("\nاین پوشه خالی است.")
        rows: list[list[dict[str, Any] | None]] = []
        for entry in chunk:
            is_dir = entry.get("type") == "dir"
            icon = "📁" if is_dir else ("⚙️" if str(entry.get("path") or "").startswith(".github/workflows/") else "📄")
            size_text = "" if is_dir else f" • {format_bytes(entry.get('size'))}"
            lines.append(f"{icon} <code>{esc(entry.get('name'), 60)}</code>{size_text}")
            op = "dir" if is_dir else "file"
            button = await self._gh_button(
                user_id,
                chat_id,
                f"{icon} {entry.get('name')}",
                {"op": op, "path": str(entry.get("path") or "")},
                "open",
            )
            rows.append([button])
        nav: list[dict[str, Any] | None] = []
        if page > 0:
            nav.append(
                await self._gh_button(
                    user_id,
                    chat_id,
                    "⬅️ صفحه قبل",
                    {"op": "dir", "path": safe_path, "page": page - 1},
                    "open",
                )
            )
        if page + 1 < pages:
            nav.append(
                await self._gh_button(
                    user_id,
                    chat_id,
                    "صفحه بعد ➡️",
                    {"op": "dir", "path": safe_path, "page": page + 1},
                    "open",
                )
            )
        if nav:
            rows.append(nav)
        rows.append(
            [
                await self._gh_button(
                    user_id, chat_id, "📄 فایل جدید", {"op": "new", "dir": safe_path}, "new"
                ),
                await self._gh_button(
                    user_id,
                    chat_id,
                    "🔄 بروزرسانی",
                    {"op": "dir", "path": safe_path, "page": page},
                    "open",
                ),
            ]
        )
        if safe_path:
            parent = safe_path.rsplit("/", 1)[0] if "/" in safe_path else ""
            rows.append(
                [
                    await self._gh_button(
                        user_id, chat_id, "⬆️ پوشه والد", {"op": "dir", "path": parent}, "open"
                    ),
                    {"text": "🏠 ریشه", "callback_data": "adm:ghrepo:0"},
                ]
            )
        else:
            rows.append([{"text": "🏠 ریشه", "callback_data": "adm:ghrepo:0"}])
        rows.append([{"text": "🔙 بازگشت", "callback_data": "adm:gh"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(rows))

    async def _gh_show_file(self, user_id: int, chat_id: int, path: str) -> None:
        gh = self._gh_service()
        if gh is None:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        try:
            file = await gh.admin_get_file(path)
        except ServiceError as exc:
            if exc.code == "is_dir":
                await self._gh_show_dir(user_id, chat_id, path, 0)
                return
            await self._send(
                chat_id,
                f"⚠️ {esc(exc.message, 400)}",
                ikb([[{"text": "📦 فایل‌های مخزن", "callback_data": "adm:ghrepo"}, {"text": "🔙 بازگشت", "callback_data": "adm:gh"}]]),
            )
            return
        content = str(file.get("content") or "")
        preview = content[:500] if content else "(خالی)"
        lines = [
            "📄 <b>جزئیات فایل</b>\n",
            f"مسیر: <code>{esc(file.get('path') or path, 160)}</code>",
            f"حجم: {format_bytes(file.get('size'))} • شناسه: <code>{esc(str(file.get('sha') or '')[:12], 12)}</code>",
            "\n<b>پیش‌نمایش:</b>",
            f"<code>{esc(preview, 500)}</code>",
        ]
        if len(content) > 500:
            lines.append("… (نمایش بخشی از محتوا)")
        rows = [
            [
                await self._gh_button(
                    user_id, chat_id, "✏️ ویرایش فایل", {"op": "file", "path": file.get("path") or path}, "edit"
                ),
                await self._gh_button(
                    user_id, chat_id, "🗑 حذف فایل", {"op": "file", "path": file.get("path") or path}, "del"
                ),
            ],
            [
                await self._gh_button(
                    user_id,
                    chat_id,
                    "🔄 بروزرسانی",
                    {"op": "file", "path": file.get("path") or path},
                    "open",
                )
            ],
        ]
        rows.extend(await self._gh_back_dir_buttons(user_id, chat_id, str(file.get("path") or path)))
        rows.append([{"text": "🔙 بازگشت", "callback_data": "adm:gh"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(rows))

    async def _handle_gh_choice(
        self, choice: dict[str, Any], action: str, user_id: int, chat_id: int, answer: Any
    ) -> None:
        await self.db.clear_session(user_id, chat_id)
        payload = choice.get("payload") if isinstance(choice.get("payload"), dict) else {}
        op = str(payload.get("op") or "")
        if op == "dir" and action == "open":
            await answer("در حال دریافت…")
            await self._gh_show_dir(
                user_id, chat_id, str(payload.get("path") or ""), int(payload.get("page") or 0)
            )
        elif op == "file" and action == "open":
            await answer("در حال دریافت…")
            await self._gh_show_file(user_id, chat_id, str(payload.get("path") or ""))
        elif op == "file" and action == "edit":
            await answer("در حال دریافت…")
            await self._gh_start_edit(user_id, chat_id, str(payload.get("path") or ""))
        elif op == "file" and action == "del":
            await self.db.drop_choice(choice["id"])
            await answer("تأیید حذف لازم است.")
            path = str(payload.get("path") or "")
            token = await self.db.add_choice(
                user_id, chat_id, "adm_gh", {"op": "delete_confirm", "path": path}, ttl=600
            )
            keyboard = ikb([
                [{"text": "🗑 تأیید حذف فایل", "callback_data": f"c:{token}:del2"}],
                [{"text": "❌ انصراف", "callback_data": "adm:ghrepo"}],
            ])
            await self._send(
                chat_id,
                "⚠️ <b>تأیید حذف فایل</b>\n\n"
                f"فایل <code>{esc(path, 160)}</code> از مخزن حذف می‌شود و یک commit جدید ساخته خواهد شد.\n\n"
                "آیا مطمئن هستید؟",
                keyboard,
            )
        elif op == "delete_confirm" and action == "del2":
            await self.db.drop_choice(choice["id"])
            await answer("در حال حذف…")
            await self._gh_delete_file(user_id, chat_id, str(payload.get("path") or ""))
        elif op == "new" and action == "new":
            await answer()
            await self._gh_start_new(user_id, chat_id, str(payload.get("dir") or ""))
        elif op == "workflow" and action == "open":
            await answer("در حال دریافت…")
            await self._gh_show_workflow(user_id, chat_id, int(payload.get("id") or 0))
        elif op == "workflow" and action == "run":
            await answer()
            await self._gh_start_run(
                user_id, chat_id, int(payload.get("id") or 0), str(payload.get("name") or "")
            )
        elif op == "workflow" and action == "toggle":
            await answer("در حال انجام…")
            await self._gh_toggle_workflow(user_id, chat_id, int(payload.get("id") or 0))
        elif op == "cancel" and action == "cancel":
            await self.db.drop_choice(choice["id"])
            await answer("در حال لغو اجرا…")
            await self._gh_cancel_run(
                user_id,
                chat_id,
                int(payload.get("run_id") or 0),
                int(payload.get("workflow_id") or 0),
            )
        elif op == "secret" and action == "open":
            await answer()
            await self._gh_show_secret(user_id, chat_id, str(payload.get("name") or ""))
        elif op == "secret" and action == "edit":
            await answer()
            await self._gh_start_secret_edit(user_id, chat_id, str(payload.get("name") or ""))
        elif op == "secret" and action == "del":
            await self.db.drop_choice(choice["id"])
            await answer("تأیید حذف لازم است.")
            name = str(payload.get("name") or "")
            token = await self.db.add_choice(
                user_id, chat_id, "adm_gh", {"op": "secret_del", "name": name}, ttl=600
            )
            keyboard = ikb([
                [{"text": "🗑 تأیید حذف سکرت", "callback_data": f"c:{token}:del2"}],
                [{"text": "❌ انصراف", "callback_data": "adm:ghsec:0"}],
            ])
            await self._send(
                chat_id,
                "⚠️ <b>تأیید حذف سکرت</b>\n\n"
                f"سکرت <code>{esc(name, 100)}</code> از مخزن حذف می‌شود. این کار قابل بازگشت نیست.\n\n"
                "آیا مطمئن هستید؟",
                keyboard,
            )
        elif op == "secret_del" and action == "del2":
            await self.db.drop_choice(choice["id"])
            await answer("در حال حذف…")
            await self._gh_delete_secret(user_id, chat_id, str(payload.get("name") or ""))
        else:
            await answer("گزینه نامعتبر است.", alert=True)

    async def _gh_start_new(self, user_id: int, chat_id: int, directory: str) -> None:
        directory = directory.strip("/")
        await self.db.set_session(user_id, chat_id, "adm_gh_new_path", {"dir": directory}, ttl=900)
        where = "/" + directory if directory else "/"
        await self._send(
            chat_id,
            "📄 <b>ساخت فایل جدید</b>\n\n"
            f"پوشه: <code>{esc(where, 160)}</code>\n\n"
            "مسیر فایل را نسبت به این پوشه بفرستید. مثال:\n"
            "<code>notes.txt</code> یا <code>scripts/test.py</code>",
            ikb([[{"text": "❌ انصراف", "callback_data": "adm:ghrepo"}]]),
        )

    async def _session_gh_new_path(
        self, user_id: int, chat_id: int, payload: dict[str, Any], text: str
    ) -> None:
        gh = self._gh_service()
        if gh is None:
            await self.db.clear_session(user_id, chat_id)
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        if not text:
            await self._send(chat_id, "⚠️ مسیر فایل را بفرستید.")
            return
        directory = str(payload.get("dir") or "").strip("/")
        relative = text.strip()
        try:
            combined = f"{directory}/{relative.lstrip('/')}" if directory else relative
            path = normalize_repo_path(combined)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 300)}")
            return
        try:
            await gh.admin_get_file(path)
        except ServiceError as exc:
            if exc.code == "is_dir":
                await self._send(chat_id, "⚠️ این مسیر یک پوشه است، نام فایل را کامل‌تر بفرستید.")
                return
            if exc.code != "not_found":
                await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
                return
        else:
            await self._send(
                chat_id,
                "⚠️ فایلی با این مسیر از قبل وجود دارد. برای تغییر آن از بخش ویرایش فایل استفاده کنید یا مسیر دیگری بفرستید.",
            )
            return
        await self.db.set_session(user_id, chat_id, "adm_gh_new_content", {"path": path}, ttl=900)
        await self._send(
            chat_id,
            "📝 <b>محتوای فایل جدید</b>\n\n"
            f"مسیر: <code>{esc(path, 160)}</code>\n\n"
            "محتوای کامل فایل را به‌صورت متن بفرستید یا یک فایل متنی UTF-8 (حداکثر ۵۱۲ کیلوبایت) ارسال کنید.",
            ikb([[{"text": "❌ انصراف", "callback_data": "adm:ghrepo"}]]),
        )

    async def _gh_extract_content(self, message: dict[str, Any]) -> str:
        document = message.get("document")
        if isinstance(document, dict):
            file_id = str(document.get("file_id") or "")
            if not file_id:
                raise ServiceError("فایل ارسالی معتبر نیست.")
            declared_size = document.get("file_size")
            if isinstance(declared_size, (int, float)) and declared_size > ADMIN_FILE_MAX_BYTES:
                raise ServiceError("حجم فایل بیشتر از حد مجاز (۵۱۲ کیلوبایت) است.")
            temp_root = Path(self.config.temp_root)
            try:
                temp_root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ServiceError("فضای موقت برای دریافت فایل در دسترس نیست.") from exc
            with tempfile.TemporaryDirectory(prefix="gh-admin-", dir=str(temp_root)) as tmp:
                dest = Path(tmp) / "upload.bin"
                try:
                    await self.api.download_file(file_id, dest, max_bytes=ADMIN_FILE_MAX_BYTES)
                except Exception as exc:  # noqa: BLE001 - provider errors vary
                    raise ServiceError("دریافت فایل ارسالی ناموفق بود.") from exc
                raw = dest.read_bytes()
            if len(raw) > ADMIN_FILE_MAX_BYTES:
                raise ServiceError("حجم فایل بیشتر از حد مجاز (۵۱۲ کیلوبایت) است.")
            if b"\x00" in raw:
                raise ServiceError("فایل باید متنی و با کدگذاری UTF-8 باشد.")
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ServiceError("فایل باید متنی و با کدگذاری UTF-8 باشد.") from exc
        text = str(message.get("text") or "")
        if text == "":
            raise ServiceError("محتوایی دریافت نشد. متن یا فایل متنی UTF-8 بفرستید یا /cancel را بزنید.")
        return text

    async def _session_gh_new_content(
        self, user_id: int, chat_id: int, payload: dict[str, Any], message: dict[str, Any]
    ) -> None:
        gh = self._gh_service()
        if gh is None:
            await self.db.clear_session(user_id, chat_id)
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        try:
            path = normalize_repo_path(str(payload.get("path") or ""))
            content = await self._gh_extract_content(message)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
            return
        try:
            result = await gh.admin_save_file(
                path, content, message=f"Create {path} via admin panel"
            )
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
            return
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(
            user_id, "admin.github.file.create", path, size=len(content.encode("utf-8"))
        )
        lines = [
            "✅ فایل جدید در مخزن ساخته شد.",
            f"مسیر: <code>{esc(result.get('path') or path, 160)}</code>",
        ]
        if result.get("commit"):
            lines.append(f"commit: <code>{esc(str(result.get('commit'))[:12], 12)}</code>")
        rows = await self._gh_back_dir_buttons(user_id, chat_id, path)
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    async def _gh_start_edit(self, user_id: int, chat_id: int, path: str) -> None:
        gh = self._gh_service()
        if gh is None:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        try:
            file = await gh.admin_get_file(path)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
            return
        if not file.get("sha"):
            await self._send(chat_id, "⚠️ شناسه فایل دریافت نشد. صفحه فایل را بروزرسانی کنید.")
            return
        safe_path = str(file.get("path") or path)
        await self.db.set_session(
            user_id, chat_id, "adm_gh_edit", {"path": safe_path, "sha": str(file["sha"])}, ttl=900
        )
        content = str(file.get("content") or "")
        preview = content[:300] if content else "(خالی)"
        await self._send(
            chat_id,
            "✏️ <b>ویرایش فایل</b>\n\n"
            f"مسیر: <code>{esc(safe_path, 160)}</code>\n"
            f"حجم فعلی: {format_bytes(file.get('size'))}\n\n"
            "محتوای کامل جدید را به‌صورت متن بفرستید یا یک فایل متنی UTF-8 (حداکثر ۵۱۲ کیلوبایت) ارسال کنید. "
            "محتوای قبلی کامل جایگزین می‌شود.\n\n"
            f"<b>پیش‌نمایش فعلی:</b>\n<code>{esc(preview, 300)}</code>",
            ikb([[{"text": "❌ انصراف", "callback_data": "adm:ghrepo"}]]),
        )

    async def _session_gh_edit(
        self, user_id: int, chat_id: int, payload: dict[str, Any], message: dict[str, Any]
    ) -> None:
        gh = self._gh_service()
        if gh is None:
            await self.db.clear_session(user_id, chat_id)
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        try:
            path = normalize_repo_path(str(payload.get("path") or ""))
            sha = str(payload.get("sha") or "")
            content = await self._gh_extract_content(message)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
            return
        try:
            result = await gh.admin_save_file(
                path,
                content,
                sha=sha or None,
                message=f"Update {path} via admin panel",
            )
        except ServiceError as exc:
            if exc.code == "conflict":
                await self.db.clear_session(user_id, chat_id)
                await self._send(
                    chat_id,
                    "⚠️ فایل از زمان باز شدن تغییر کرده است. صفحه فایل را دوباره باز کنید و ویرایش را از نو آغاز کنید.",
                    ikb([[{"text": "🔄 تلاش دوباره", "callback_data": "adm:ghrepo"}, {"text": "🔙 بازگشت", "callback_data": "adm:gh"}]]),
                )
                return
            await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
            return
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(
            user_id, "admin.github.file.update", path, size=len(content.encode("utf-8"))
        )
        lines = [
            "✅ فایل با موفقیت به‌روزرسانی شد.",
            f"مسیر: <code>{esc(result.get('path') or path, 160)}</code>",
        ]
        if result.get("commit"):
            lines.append(f"commit: <code>{esc(str(result.get('commit'))[:12], 12)}</code>")
        rows = await self._gh_back_dir_buttons(user_id, chat_id, path)
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    async def _gh_delete_file(self, user_id: int, chat_id: int, path: str) -> None:
        gh = self._gh_service()
        if gh is None:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        try:
            safe_path = normalize_repo_path(path)
            file = await gh.admin_get_file(safe_path)
            if not file.get("sha"):
                raise ServiceError("شناسه فایل دریافت نشد. صفحه فایل را بروزرسانی کنید.")
            result = await gh.admin_delete_file(
                safe_path, str(file["sha"]), message=f"Delete {safe_path} via admin panel"
            )
        except ServiceError as exc:
            await self._send(
                chat_id,
                f"⚠️ {esc(exc.message, 400)}",
                ikb([[{"text": "📦 فایل‌های مخزن", "callback_data": "adm:ghrepo"}, {"text": "🔙 بازگشت", "callback_data": "adm:gh"}]]),
            )
            return
        await self.db.audit(user_id, "admin.github.file.delete", safe_path)
        lines = [
            "🗑 فایل از مخزن حذف شد.",
            f"مسیر: <code>{esc(safe_path, 160)}</code>",
        ]
        if result.get("commit"):
            lines.append(f"commit: <code>{esc(str(result.get('commit'))[:12], 12)}</code>")
        rows = await self._gh_back_dir_buttons(user_id, chat_id, safe_path)
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    async def _gh_workflows(self, user_id: int, chat_id: int, page: int = 0) -> None:
        gh = self._gh_service()
        if gh is None:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        try:
            workflows = await gh.admin_list_workflows()
        except ServiceError as exc:
            await self._send(
                chat_id,
                f"⚠️ {esc(exc.message, 400)}",
                ikb([[{"text": "🔄 تلاش دوباره", "callback_data": "adm:ghws:0"}, {"text": "🔙 بازگشت", "callback_data": "adm:gh"}]]),
            )
            return
        workflows = [item for item in workflows if isinstance(item, dict) and item.get("id")]
        total = len(workflows)
        pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
        page = max(0, min(page, pages - 1))
        chunk = workflows[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]
        lines = ["⚙️ <b>اکشن‌های گیت‌هاب (Workflows)</b>\n"]
        if not workflows:
            lines.append("هیچ workflow در این مخزن پیدا نشد.")
        rows: list[list[dict[str, Any] | None]] = []
        for workflow in chunk:
            state = str(workflow.get("state") or "")
            state_label = "فعال ✅" if state == "active" else ("غیرفعال ⏸" if "disabled" in state else esc(state or "نامشخص", 24))
            lines.append(
                f"⚙️ <b>{esc(workflow.get('name'), 80)}</b> • {state_label}\n"
                f"   <code>{esc(workflow.get('path'), 100)}</code>"
            )
            button = await self._gh_button(
                user_id,
                chat_id,
                f"⚙️ {workflow.get('name')}",
                {"op": "workflow", "id": int(workflow["id"]), "name": str(workflow.get("name") or "")},
                "open",
            )
            rows.append([button])
        nav: list[dict[str, Any] | None] = []
        if page > 0:
            nav.append({"text": "⬅️ صفحه قبل", "callback_data": f"adm:ghws:{page - 1}"})
        if page + 1 < pages:
            nav.append({"text": "صفحه بعد ➡️", "callback_data": f"adm:ghws:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append([
            {"text": "🔄 بروزرسانی", "callback_data": f"adm:ghws:{page}"},
            {"text": "🔙 بازگشت", "callback_data": "adm:gh"},
        ])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(rows))

    async def _gh_show_workflow(self, user_id: int, chat_id: int, workflow_id: int) -> None:
        gh = self._gh_service()
        if gh is None or workflow_id <= 0:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب یا شناسه workflow در دسترس نیست.")
            return
        try:
            workflow = await gh.admin_get_workflow(workflow_id)
            runs = await gh.admin_workflow_runs(workflow_id, limit=5)
        except ServiceError as exc:
            await self._send(
                chat_id,
                f"⚠️ {esc(exc.message, 400)}",
                ikb([[{"text": "⚙️ اکشن‌ها", "callback_data": "adm:ghws:0"}, {"text": "🔙 بازگشت", "callback_data": "adm:gh"}]]),
            )
            return
        state = str(workflow.get("state") or "")
        active = state == "active"
        state_label = "فعال ✅" if active else ("غیرفعال ⏸" if "disabled" in state else esc(state or "نامشخص", 24))
        lines = [
            f"⚙️ <b>{esc(workflow.get('name'), 80)}</b>\n",
            f"مسیر: <code>{esc(workflow.get('path'), 100)}</code>",
            f"وضعیت: {state_label}",
        ]
        if runs:
            lines.append("\n🕘 <b>اجراهای اخیر:</b>")
            for run in runs:
                status = str(run.get("status") or "")
                conclusion = str(run.get("conclusion") or "")
                if status == "completed":
                    if conclusion == "success":
                        icon = "✅"
                    elif conclusion in {"failure", "timed_out", "startup_failure"}:
                        icon = "❌"
                    elif conclusion == "cancelled":
                        icon = "⛔️"
                    else:
                        icon = "⚪️"
                    label = conclusion or "completed"
                elif status in GH_WORKFLOW_ACTIVE_STATES:
                    icon, label = "⏳", status
                else:
                    icon, label = "⚪️", status or "نامشخص"
                lines.append(
                    f"{icon} <b>#{run.get('run_number')}</b> • {esc(label, 24)} • شاخه <code>{esc(run.get('branch') or '-', 40)}</code>\n"
                    f"   {format_tehran(run.get('created_at'))} • {esc(run.get('title'), 70)}"
                )
        else:
            lines.append("\nهنوز اجرایی برای این workflow ثبت نشده است.")
        workflow_payload = {
            "op": "workflow",
            "id": int(workflow.get("id") or workflow_id),
            "name": str(workflow.get("name") or ""),
        }
        rows: list[list[dict[str, Any] | None]] = [
            [
                await self._gh_button(user_id, chat_id, "▶️ اجرا", workflow_payload, "run"),
                await self._gh_button(
                    user_id,
                    chat_id,
                    "⏸ غیرفعال‌سازی" if active else "✅ فعال‌سازی",
                    workflow_payload,
                    "toggle",
                ),
            ]
        ]
        for run in runs:
            if str(run.get("status") or "") in GH_WORKFLOW_ACTIVE_STATES and run.get("id"):
                rows.append([
                    await self._gh_button(
                        user_id,
                        chat_id,
                        f"⛔️ لغو اجرای #{run.get('run_number')}",
                        {"op": "cancel", "run_id": int(run["id"]), "workflow_id": workflow_id},
                        "cancel",
                    )
                ])
        rows.append([
            {"text": "🔄 بروزرسانی", "callback_data": f"adm:ghw:{workflow_id}"},
            {"text": "🔙 اکشن‌ها", "callback_data": "adm:ghws:0"},
        ])
        rows.append([{"text": "🐙 گیت‌هاب", "callback_data": "adm:gh"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(rows))

    async def _gh_start_run(
        self, user_id: int, chat_id: int, workflow_id: int, name: str
    ) -> None:
        if workflow_id <= 0:
            await self._send(chat_id, "⚠️ شناسه workflow نامعتبر است.")
            return
        await self.db.set_session(
            user_id,
            chat_id,
            "adm_gh_run",
            {"workflow_id": workflow_id, "name": name[:100]},
            ttl=600,
        )
        title = name or f"#{workflow_id}"
        await self._send(
            chat_id,
            "▶️ <b>اجرای workflow</b>\n\n"
            f"نام: <b>{esc(title, 80)}</b>\n\n"
            "شاخه را به‌تنهایی یا همراه با ورودی‌های JSON بفرستید:\n"
            "<code>main</code>\n"
            "<code>main {\"reason\":\"manual\"}</code>\n"
            "برای استفاده از شاخه پیش‌فرض مخزن <code>-</code> بفرستید.\n\n"
            "⚠️ اگر workflow محدودیت هم‌زمانی داشته باشد، اجرای جدید تا پایان اجرای فعلی در صف می‌ماند.",
            ikb([[{"text": "❌ انصراف", "callback_data": f"adm:ghw:{workflow_id}"}]]),
        )

    async def _session_gh_run(
        self, user_id: int, chat_id: int, payload: dict[str, Any], text: str
    ) -> None:
        gh = self._gh_service()
        if gh is None:
            await self.db.clear_session(user_id, chat_id)
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        workflow_id = int(payload.get("workflow_id") or 0)
        name = str(payload.get("name") or "")
        if workflow_id <= 0 or not text:
            await self._send(chat_id, "⚠️ نام شاخه را بفرستید.")
            return
        parts = text.split(maxsplit=1)
        inputs: dict[str, str] = {}
        try:
            if parts[0] in {"-", "default"}:
                info = await gh.admin_repo_info()
                ref = validate_branch(str(info.get("default_branch") or "main"))
            else:
                ref = validate_branch(parts[0])
            if len(parts) > 1:
                try:
                    raw_inputs = json.loads(parts[1])
                except ValueError as exc:
                    raise ServiceError(
                        'ورودی‌های JSON معتبر نیست. مثال: main {"reason":"manual"}'
                    ) from exc
                if not isinstance(raw_inputs, dict):
                    raise ServiceError("ورودی‌های workflow باید یک JSON object باشند.")
                for key, value in raw_inputs.items():
                    if not isinstance(key, str) or not key or len(key) > 100:
                        raise ServiceError("نام ورودی‌های workflow معتبر نیست.")
                    if isinstance(value, bool):
                        inputs[key] = "true" if value else "false"
                    elif isinstance(value, (str, int, float)):
                        inputs[key] = str(value)
                    else:
                        raise ServiceError("مقدار ورودی‌ها باید رشته، عدد یا true/false باشد.")
                if len(inputs) > 20 or any(len(value) > 2000 for value in inputs.values()):
                    raise ServiceError("ورودی‌های ارسالی بیش از حد مجاز است.")
            await gh.admin_workflow_dispatch(workflow_id, ref, inputs or None)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
            return
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(
            user_id,
            "admin.github.workflow.dispatch",
            str(workflow_id),
            ref=ref,
            workflow=name[:80],
            inputs=sorted(inputs),
        )
        lines = [
            "✅ درخواست اجرای workflow ثبت شد.",
            f"نام: <b>{esc(name or f'#{workflow_id}', 80)}</b>",
            f"شاخه: <code>{esc(ref, 80)}</code>",
        ]
        if inputs:
            lines.append("ورودی‌ها: <code>" + esc(", ".join(sorted(inputs)), 120) + "</code>")
        lines.append("\nاجرای جدید ممکن است چند لحظه بعد در لیست اجراها ظاهر شود.")
        rows = [
            [
                {"text": "🔄 مشاهده workflow", "callback_data": f"adm:ghw:{workflow_id}"},
                {"text": "⚙️ اکشن‌ها", "callback_data": "adm:ghws:0"},
            ]
        ]
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    async def _gh_toggle_workflow(self, user_id: int, chat_id: int, workflow_id: int) -> None:
        gh = self._gh_service()
        if gh is None or workflow_id <= 0:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب یا شناسه workflow در دسترس نیست.")
            return
        try:
            workflow = await gh.admin_get_workflow(workflow_id)
            enable = str(workflow.get("state") or "") != "active"
            await gh.admin_workflow_toggle(workflow_id, enable=enable)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
            return
        await self.db.audit(
            user_id,
            "admin.github.workflow.enable" if enable else "admin.github.workflow.disable",
            str(workflow_id),
            workflow=str(workflow.get("name") or "")[:80],
        )
        state_text = "فعال شد" if enable else "غیرفعال شد"
        await self._send(chat_id, f"{'✅' if enable else '⏸'} workflow «{esc(workflow.get('name'), 80)}» {state_text}.")
        await self._gh_show_workflow(user_id, chat_id, workflow_id)

    async def _gh_cancel_run(
        self, user_id: int, chat_id: int, run_id: int, workflow_id: int
    ) -> None:
        gh = self._gh_service()
        if gh is None or run_id <= 0:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب یا شناسه اجرا در دسترس نیست.")
            return
        try:
            await gh.admin_cancel_run(run_id)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 400)}")
            return
        await self.db.audit(
            user_id, "admin.github.run.cancel", str(run_id), workflow_id=workflow_id
        )
        await self._send(chat_id, f"⛔️ درخواست لغو اجرای <code>{run_id}</code> فرستاده شد.")
        if workflow_id > 0:
            await self._gh_show_workflow(user_id, chat_id, workflow_id)

    async def _gh_secrets(self, user_id: int, chat_id: int, page: int = 0) -> None:
        gh = self._gh_service()
        if gh is None:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        try:
            data = await gh.admin_list_secrets()
        except ServiceError as exc:
            await self._send(
                chat_id,
                f"⚠️ {esc(exc.message, 400)}",
                ikb([[{"text": "🔄 تلاش دوباره", "callback_data": "adm:ghsec:0"}, {"text": "🔙 بازگشت", "callback_data": "adm:gh"}]]),
            )
            return
        secrets_list = data.get("secrets") if isinstance(data, dict) else []
        secrets_list = [item for item in secrets_list or [] if isinstance(item, dict) and item.get("name")]
        total = int(data.get("total_count") or len(secrets_list)) if isinstance(data, dict) else len(secrets_list)
        pages = max(1, (len(secrets_list) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
        page = max(0, min(page, pages - 1))
        chunk = secrets_list[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]
        lines = [
            "🔑 <b>سکرت‌های Actions</b>\n",
            f"تعداد: {total}",
            "مقادیر سکرت‌ها از گیت‌هاب خوانده نمی‌شوند؛ فقط نام و زمان بروزرسانی قابل مشاهده است.",
        ]
        if not secrets_list:
            lines.append("\nهنوز سکرتی در این مخزن ثبت نشده است.")
        rows: list[list[dict[str, Any] | None]] = []
        for item in chunk:
            name = str(item.get("name") or "")
            updated = format_tehran(item.get("updated_at")) if item.get("updated_at") else "نامشخص"
            lines.append(f"🔑 <code>{esc(name, 80)}</code> • {updated}")
            button = await self._gh_button(
                user_id, chat_id, f"🔑 {name}", {"op": "secret", "name": name}, "open"
            )
            rows.append([button])
        nav: list[dict[str, Any] | None] = []
        if page > 0:
            nav.append({"text": "⬅️ صفحه قبل", "callback_data": f"adm:ghsec:{page - 1}"})
        if page + 1 < pages:
            nav.append({"text": "صفحه بعد ➡️", "callback_data": f"adm:ghsec:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append([
            {"text": "➕ افزودن سکرت", "callback_data": "adm:ghsecadd"},
            {"text": "🔄 بروزرسانی", "callback_data": f"adm:ghsec:{page}"},
        ])
        rows.append([{"text": "🔙 بازگشت", "callback_data": "adm:gh"}])
        await self._send(chat_id, "\n".join(lines)[:3900], ikb(rows))

    async def _gh_show_secret(self, user_id: int, chat_id: int, name: str) -> None:
        try:
            safe_name = validate_secret_name(name)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 300)}")
            return
        lines = [
            "🔑 <b>مدیریت سکرت Actions</b>\n",
            f"نام: <code>{esc(safe_name, 100)}</code>",
            "\nمقدار این سکرت از گیت‌هاب خوانده نمی‌شود. می‌توانید مقدار جدیدی جایگزین کنید یا سکرت را حذف کنید.",
        ]
        rows = [
            [
                await self._gh_button(user_id, chat_id, "✏️ جایگزینی مقدار", {"op": "secret", "name": safe_name}, "edit"),
                await self._gh_button(user_id, chat_id, "🗑 حذف سکرت", {"op": "secret", "name": safe_name}, "del"),
            ],
            [{"text": "🔑 لیست سکرت‌ها", "callback_data": "adm:ghsec:0"}, {"text": "🔙 بازگشت", "callback_data": "adm:gh"}],
        ]
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    async def _gh_start_secret_add(self, user_id: int, chat_id: int) -> None:
        if self._gh_service() is None:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        await self.db.set_session(user_id, chat_id, "adm_gh_sec_name", {}, ttl=300)
        await self._send(
            chat_id,
            "➕ <b>افزودن سکرت Actions</b>\n\n"
            "نام سکرت را بفرستید. فقط حروف انگلیسی، عدد و _ مجاز است و نباید با <code>GITHUB_</code> شروع شود.\n"
            "مثال: <code>BOT_GITHUB_TOKEN</code>\n\n"
            "برای توکن مدیریت مخزن، نام <code>BOT_GITHUB_TOKEN</code> توصیه می‌شود.",
            ikb([[{"text": "❌ انصراف", "callback_data": "adm:ghsec:0"}]]),
        )

    async def _session_gh_sec_name(self, user_id: int, chat_id: int, text: str) -> None:
        try:
            name = validate_secret_name(text)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 300)}")
            return
        await self.db.set_session(user_id, chat_id, "adm_gh_sec_value", {"name": name}, ttl=180)
        await self._send(
            chat_id,
            "🔐 <b>مقدار سکرت</b>\n\n"
            f"نام: <code>{esc(name, 100)}</code>\n\n"
            "مقدار جدید را در یک پیام بفرستید. پیام شما بلافاصله پس از دریافت از گفتگو حذف می‌شود و مقدار "
            "در پایگاه داده، لاگ یا گزارش‌ها ذخیره نمی‌شود.\n\n"
            "⏱ این مرحله تا ۳ دقیقه معتبر است. برای لغو /cancel را بفرستید.",
            ikb([[{"text": "❌ انصراف", "callback_data": "adm:ghsec:0"}]]),
        )

    async def _gh_start_secret_edit(self, user_id: int, chat_id: int, name: str) -> None:
        try:
            safe_name = validate_secret_name(name)
        except ServiceError as exc:
            await self._send(chat_id, f"⚠️ {esc(exc.message, 300)}")
            return
        await self.db.set_session(user_id, chat_id, "adm_gh_sec_value", {"name": safe_name}, ttl=180)
        await self._send(
            chat_id,
            "🔐 <b>مقدار جدید سکرت</b>\n\n"
            f"نام: <code>{esc(safe_name, 100)}</code>\n\n"
            "مقدار جدید را در یک پیام بفرستید. پیام شما بلافاصله پس از دریافت از گفتگو حذف می‌شود و مقدار "
            "در پایگاه داده، لاگ یا گزارش‌ها ذخیره نمی‌شود.\n\n"
            "⏱ این مرحله تا ۳ دقیقه معتبر است. برای لغو /cancel را بفرستید.",
            ikb([[{"text": "❌ انصراف", "callback_data": "adm:ghsec:0"}]]),
        )

    async def _gh_delete_user_message(self, chat_id: int, message: dict[str, Any]) -> None:
        message_id = message.get("message_id")
        if not isinstance(message_id, int) or message_id <= 0:
            return
        try:
            await self.api.delete_message(chat_id, message_id)
        except Exception:  # noqa: BLE001 - deletion is best effort
            log.warning("could not delete admin secret message")

    async def _session_gh_sec_value(
        self,
        user_id: int,
        chat_id: int,
        payload: dict[str, Any],
        message: dict[str, Any],
        raw_text: str,
    ) -> None:
        gh = self._gh_service()
        if gh is None:
            await self.db.clear_session(user_id, chat_id)
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        await self._gh_delete_user_message(chat_id, message)
        name = str(payload.get("name") or "")
        if not raw_text:
            await self._send(
                chat_id,
                "⚠️ مقدار سکرت خالی است. یک مقدار غیرخالی بفرستید یا /cancel را بزنید.",
                ikb([[{"text": "❌ انصراف", "callback_data": "adm:ghsec:0"}]]),
            )
            return
        try:
            safe_name = validate_secret_name(name)
            result = await gh.admin_set_secret(safe_name, raw_text)
        except ServiceError as exc:
            await self._send(
                chat_id,
                f"⚠️ {esc(exc.message, 400)}",
                ikb([[{"text": "🔑 لیست سکرت‌ها", "callback_data": "adm:ghsec:0"}]]),
            )
            return
        await self.db.clear_session(user_id, chat_id)
        await self.db.audit(user_id, "admin.github.secret.set", safe_name)
        await self._send(
            chat_id,
            "✅ سکرت با موفقیت ذخیره شد.\n"
            f"نام: <code>{esc(result.get('name') or safe_name, 100)}</code>\n\n"
            "مقدار سکرت نمایش داده نمی‌شود. برای اعمال در اجراهای بعدی workflow، ربات را دوباره اجرا کنید.",
            ikb([[{"text": "🔑 سکرت‌ها", "callback_data": "adm:ghsec:0"}, {"text": "🐙 گیت‌هاب", "callback_data": "adm:gh"}]]),
        )

    async def _gh_delete_secret(self, user_id: int, chat_id: int, name: str) -> None:
        gh = self._gh_service()
        if gh is None:
            await self._send(chat_id, "⚠️ سرویس گیت‌هاب در دسترس نیست.")
            return
        try:
            safe_name = validate_secret_name(name)
            result = await gh.admin_delete_secret(safe_name)
        except ServiceError as exc:
            await self._send(
                chat_id,
                f"⚠️ {esc(exc.message, 400)}",
                ikb([[{"text": "🔑 سکرت‌ها", "callback_data": "adm:ghsec:0"}]]),
            )
            return
        await self.db.audit(user_id, "admin.github.secret.delete", safe_name)
        await self._send(
            chat_id,
            f"🗑 سکرت <code>{esc(result.get('name') or safe_name, 100)}</code> از مخزن حذف شد.",
            ikb([[{"text": "🔑 سکرت‌ها", "callback_data": "adm:ghsec:0"}, {"text": "🐙 گیت‌هاب", "callback_data": "adm:gh"}]]),
        )
