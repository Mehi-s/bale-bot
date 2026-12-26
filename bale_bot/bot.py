from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .admin import AdminPanel
from .ads import AdService
from .api import BaleAPI, BaleError
from .backups import BackupManager
from .broadcasts import BroadcastService
from .config import Config
from .delivery import Delivery, DeliveryError
from .jobs import JobManager, ikb, url_button
from .payments import PaymentService
from .quota import DOWNLOAD_KINDS, QuotaError, QuotaService
from .services.errors import ServiceError
from .services.github import parse_github_input
from .storage import Database
from .util import esc, format_bytes, format_tehran, safe_url

log = logging.getLogger("bale_bot.bot")

BTN_YT_SEARCH = "🔍 جستجوی یوتیوب"
BTN_YT_CHANNEL = "📺 کانال یوتیوب"
BTN_TG_POSTS = "📢 پست‌های تلگرام"
BTN_WEB_SEARCH = "🌐 جستجوی وب"
BTN_READ_PAGE = "📄 خواندن صفحه وب"
BTN_URL_FILE = "📥 دانلود فایل لینک"
BTN_GITHUB = "🐙 گیت‌هاب"
BTN_ACCOUNT = "👤 حساب من"
BTN_BUY = "💎 خرید اشتراک"
BTN_SUPPORT = "🆘 پشتیبانی"
BTN_ADMIN = "🛠 پنل مدیریت"

PROMPTS: dict[str, str] = {
    "yt_search": "🔍 <b>جستجوی ویدیو در یوتیوب</b>\n\nعبارت جستجو را بفرستید.\nمثال: آموزش پایتون",
    "yt_channel_search": "🔎 <b>جستجوی کانال یوتیوب</b>\n\nنام کانال موردنظر را بفرستید تا کانال‌های مرتبط پیدا شوند.\nمثال: Veritasium",
    "yt_channel_recent": "📺 <b>ویدیوهای اخیر کانال یوتیوب</b>\n\nنام کاربری یا نشانی کانال را بفرستید.\nمثال: @veritasium یا https://youtube.com/@veritasium",
    "tg_channel": "📢 <b>پست‌های اخیر کانال تلگرام</b>\n\nنام کاربری کانال عمومی را بفرستید.\nمثال: @channel\n\n🔒 فقط کانال‌هایی که پیش‌نمایش وب عمومی دارند پشتیبانی می‌شوند؛ کانال خصوصی قابل خواندن نیست.\n💎 این قابلیت شامل دانلود رسانه است و ویژه کاربران پریمیوم است.",
    "web_search": "🌐 <b>جستجوی وب</b>\n\nعبارت جستجو را بفرستید.\nمثال: بهترین زبان‌های برنامه‌نویسی ۲۰۲۶",
    "read_page": "📄 <b>خواندن صفحه وب</b>\n\nنشانی کامل صفحه را بفرستید.\nمثال: https://example.com/article\n\nمتن اصلی صفحه استخراج و همراه با فایل متنی ارسال می‌شود.",
    "url_file": "📥 <b>دانلود فایل از نشانی</b>\n\nنشانی مستقیم فایل را بفرستید (http یا https).\nمثال: https://example.com/file.pdf\n\n💎 این قابلیت ویژه کاربران پریمیوم است.",
    "gh_search": "🐙 <b>جستجوی مخزن گیت‌هاب</b>\n\nعبارت جستجو را بفرستید.\nمثال: telegram bot python\n\nبرای باز کردن مستقیم، نشانی مخزن، نسخه‌ها یا پوشه‌ها را هم می‌پذیریم؛ مثل https://github.com/python/cpython",
    "gh_repo_input": "📦 <b>مشاهده مخزن گیت‌هاب</b>\n\nنام مخزن به شکل owner/repo یا نشانی کامل گیت‌هاب را بفرستید.\nمثال: python/cpython یا https://github.com/python/cpython\n\nنشانی نسخه‌ها (releases) یا پوشه‌های مخزن (tree) هم پذیرفته می‌شود.",
    "support_message": "✍️ <b>ارسال پیام به پشتیبانی</b>\n\nپیام خود را بنویسید تا تیکت جدید ثبت شود. پاسخ پشتیبانی در همین گفتگو برای شما ارسال می‌شود.",
    "buy_coupon": "🏷 کد تخفیف خود را وارد کنید.",
}

COMMANDS = [
    {"command": "start", "description": "شروع و منوی اصلی"},
    {"command": "menu", "description": "نمایش منوی اصلی"},
    {"command": "status", "description": "وضعیت حساب و اشتراک"},
    {"command": "buy", "description": "خرید اشتراک پریمیوم"},
    {"command": "help", "description": "راهنمای قابلیت‌ها"},
    {"command": "cancel", "description": "لغو عملیات جاری"},
]


def _github_job_for(parsed: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    view = parsed.get("view")
    repo = parsed.get("repo")
    if view == "browse":
        return "github_browse", {"repo": repo, "path": parsed.get("path") or ""}
    if view == "releases":
        return "github_releases", {"repo": repo}
    if view == "release":
        return "github_release", {"repo": repo, "tag": parsed.get("tag") or ""}
    return "github_repo", {"repo": repo}


def _looks_like_github_link(text: str) -> bool:
    low = text.strip().lower()
    if not low or any(ch.isspace() for ch in low):
        return False
    prefixes = (
        "https://github.com/",
        "http://github.com/",
        "github.com/",
        "www.github.com/",
        "https://www.github.com/",
        "http://www.github.com/",
        "git@github.com:",
    )
    return low.startswith(prefixes)


class Bot:
    def __init__(
        self,
        config: Config,
        db: Database,
        api: BaleAPI,
        quota: QuotaService,
        manager: JobManager,
        delivery: Delivery,
        backups: BackupManager,
        payments: PaymentService,
        ads: AdService,
        broadcasts: BroadcastService,
    ) -> None:
        self.config = config
        self.db = db
        self.api = api
        self.quota = quota
        self.manager = manager
        self.delivery = delivery
        self.backups = backups
        self.payments = payments
        self.ads = ads
        self.broadcasts = broadcasts
        self.admin = AdminPanel(self, db, config, api, quota, delivery, backups, payments, manager, ads, broadcasts)
        self._join_cache: dict[int, tuple[float, bool]] = {}
        self._updates_event = asyncio.Event()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._poll_task: asyncio.Task[None] | None = None
        self._processor_task: asyncio.Task[None] | None = None
        self._prune_task: asyncio.Task[None] | None = None
        self._backup_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    # --- Lifecycle -------------------------------------------------------
    def request_restore_shutdown(self) -> None:
        self._stop_event.set()

    def request_stop(self) -> None:
        self._stop_event.set()

    def invalidate_join_cache(self) -> None:
        self._join_cache.clear()

    async def _wait_stop(self) -> None:
        deadline = time.time() + self.config.segment_seconds
        if self.config.deadline_epoch is not None:
            deadline = min(deadline, self.config.deadline_epoch)
        while not self._stop_event.is_set() and not self.backups.restore_requested:
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=min(remaining, 1.0))
            except TimeoutError:
                continue

    async def run(self) -> None:
        await self.db.sync_owners(self.config.owners)
        try:
            await self.api.set_my_commands(COMMANDS)
        except BaleError as exc:
            log.warning("setMyCommands failed: %s", exc)
        await self.manager.start()
        await self.broadcasts.start()
        self._updates_event.clear()
        self._stop_event.clear()
        self._poll_task = asyncio.create_task(self._poll_loop(), name="bale-poller")
        self._processor_task = asyncio.create_task(self._processor_loop(), name="update-processor")
        self._prune_task = asyncio.create_task(self._prune_loop(), name="pruner")
        if self.backups.configured:
            self._backup_task = asyncio.create_task(
                self.backups.periodic_loop(self._stop_event), name="periodic-backup"
            )
        try:
            await self._wait_stop()
        finally:
            log.info("bot stopping (restore=%s)", self.backups.restore_requested)
            if self._poll_task is not None:
                self._poll_task.cancel()
                await asyncio.gather(self._poll_task, return_exceptions=True)
            if self._processor_task is not None:
                self._processor_task.cancel()
                await asyncio.gather(self._processor_task, return_exceptions=True)
            if self._prune_task is not None:
                self._prune_task.cancel()
                await asyncio.gather(self._prune_task, return_exceptions=True)
            if self._backup_task is not None:
                self._backup_task.cancel()
                await asyncio.gather(self._backup_task, return_exceptions=True)
            await self.manager.stop(grace=2.0 if self.backups.restore_requested else 20.0)
            await self.broadcasts.stop(grace=2.0 if self.backups.restore_requested else 15.0)
            for task in list(self._bg_tasks):
                task.cancel()
            if self._bg_tasks:
                await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()

    # --- Polling and processing -----------------------------------------
    async def _poll_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set() and not self.backups.restore_requested:
            try:
                offset_raw = await self.db.meta_get("offset")
                offset = int(offset_raw) if offset_raw else None
                updates = await self.api.get_updates(
                    offset=offset if offset and offset > 0 else None, timeout=25, limit=50
                )
                backoff = 1.0
                if updates:
                    await self.db.store_updates(updates)
                    self._updates_event.set()
                try:
                    await self.db.health("bale_api", True, "ok")
                except Exception:  # pragma: no cover
                    pass
            except asyncio.CancelledError:
                raise
            except BaleError as exc:
                log.warning("getUpdates failed: %s", exc)
                try:
                    await self.db.health("bale_api", False, exc.description)
                except Exception:  # pragma: no cover
                    pass
                if exc.code == 409:
                    await asyncio.sleep(5)
                else:
                    await asyncio.sleep(min(20.0, backoff))
                    backoff = min(20.0, backoff * 1.6)
            except Exception as exc:  # noqa: BLE001
                log.exception("poll loop error")
                try:
                    await self.db.health("bale_api", False, str(exc))
                except Exception:  # pragma: no cover
                    pass
                await asyncio.sleep(min(20.0, backoff))
                backoff = min(20.0, backoff * 1.6)

    async def _processor_loop(self) -> None:
        while not self._stop_event.is_set() and not self.backups.restore_requested:
            try:
                batch = await self.db.pending_updates(limit=20)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("reading pending updates failed")
                await asyncio.sleep(1)
                continue
            if not batch:
                self._updates_event.clear()
                try:
                    await asyncio.wait_for(self._updates_event.wait(), timeout=1.0)
                except TimeoutError:
                    pass
                continue
            for update_id, update in batch:
                if self._stop_event.is_set() or self.backups.restore_requested:
                    break
                try:
                    await asyncio.wait_for(self.handle_update(update), timeout=75)
                except TimeoutError:
                    log.error("update %s timed out", update_id)
                    try:
                        await self.db.audit(0, "update.timeout", str(update_id))
                    except Exception:  # pragma: no cover
                        pass
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    log.exception("update %s handling failed", update_id)
                finally:
                    try:
                        await self.db.mark_processed(update_id)
                    except Exception:  # pragma: no cover
                        log.exception("could not mark update %s processed", update_id)

    async def _prune_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.db.prune_expired()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("prune failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=300)
            except TimeoutError:
                continue

    # --- Membership gate -------------------------------------------------
    async def _check_membership(self, user_id: int, chat_id: int, *, force: bool = False) -> bool:
        channels = await self.db.fetchall(
            "SELECT * FROM channels WHERE kind='mandatory' AND enabled=1 ORDER BY position, id"
        )
        if not channels:
            return True
        now = time.monotonic()
        if not force:
            cached = self._join_cache.get(user_id)
            if cached and cached[0] > now and cached[1]:
                return True
        missing: list[dict[str, Any]] = []
        for channel in channels:
            ref = str(channel["ref"] or "").strip()
            if not ref:
                continue
            try:
                member = await self.api.call("getChatMember", {"chat_id": ref, "user_id": user_id})
            except BaleError as exc:
                # If Bale does not expose membership for this channel, fail-open rather than lock all users out.
                log.warning("mandatory membership check failed for %s: %s", ref, exc)
                await self.db.health("membership_gate", False, f"{ref}: {exc.description[:150]}")
                continue
            status = str(member.get("status") or "") if isinstance(member, dict) else ""
            allowed = status in {"creator", "administrator", "member"}
            if status == "restricted" and isinstance(member, dict) and member.get("is_member"):
                allowed = True
            if not allowed:
                missing.append(channel)
        if not missing:
            self._join_cache[user_id] = (now + 300, True)
            return True
        self._join_cache[user_id] = (now + 15, False)
        rows: list[list[dict[str, Any] | None]] = []
        for channel in missing:
            ref = str(channel["ref"] or "")
            url = safe_url(channel.get("url"))
            if not url:
                username = ref.lstrip("@")
                url = f"https://ble.ir/{username}" if ref.startswith("@") else None
            label = str(channel.get("title") or ref)
            rows.append([url_button(f"➕ عضویت در {label}", url)])
        rows.append([{"text": "✅ عضو شدم", "callback_data": "check:join"}])
        text = "🔐 <b>عضویت اجباری در کانال‌ها</b>\n\nبرای استفاده از ربات ابتدا در کانال(های) زیر عضو شوید، سپس روی «عضو شدم» بزنید:"
        try:
            await self.delivery.send_text(chat_id, text, ikb(rows))
        except DeliveryError:
            pass
        return False

    # --- Keyboards and messages -----------------------------------------
    @staticmethod
    def main_keyboard(show_admin: bool = False) -> dict[str, Any]:
        rows = [
            [{"text": BTN_YT_SEARCH}, {"text": BTN_YT_CHANNEL}],
            [{"text": BTN_TG_POSTS}, {"text": BTN_WEB_SEARCH}],
            [{"text": BTN_READ_PAGE}, {"text": BTN_URL_FILE}],
            [{"text": BTN_GITHUB}, {"text": BTN_ACCOUNT}],
            [{"text": BTN_BUY}, {"text": BTN_SUPPORT}],
        ]
        if show_admin:
            rows.append([{"text": BTN_ADMIN}])
        return {"keyboard": rows, "resize_keyboard": True}

    async def _send(self, chat_id: int, text: str, keyboard: dict[str, Any] | None = None) -> None:
        try:
            await self.delivery.send_text(chat_id, text, keyboard)
        except DeliveryError as exc:
            log.warning("send failed for %s: %s", chat_id, exc)

    def _schedule_ad(self, user_id: int, chat_id: int, role: str | None) -> None:
        if role is not None or user_id in self.config.owners:
            return

        async def runner() -> None:
            try:
                await self.ads.maybe_send(user_id, chat_id)
            except Exception:  # noqa: BLE001
                log.exception("ad delivery error")

        task = asyncio.create_task(runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    # --- Update entrypoint ----------------------------------------------
    async def handle_update(self, update: dict[str, Any]) -> None:
        if isinstance(update.get("pre_checkout_query"), dict):
            await self.payments.handle_pre_checkout(update["pre_checkout_query"])
            return
        if isinstance(update.get("callback_query"), dict):
            await self._handle_callback(update)
            return
        message = update.get("message")
        if not isinstance(message, dict):
            return
        await self._handle_message(update, message)

    async def _handle_message(self, update: dict[str, Any], message: dict[str, Any]) -> None:
        from_user = message.get("from") if isinstance(message.get("from"), dict) else {}
        user_id = int(from_user.get("id") or 0)
        if not user_id:
            return
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = int(chat.get("id") or user_id)
        update_id = update.get("update_id") if isinstance(update.get("update_id"), int) else None
        user = await self.db.ensure_user(user_id, from_user.get("username"), from_user.get("first_name"))
        if isinstance(message.get("successful_payment"), dict):
            await self.payments.handle_successful_payment(message, user_id)
            return
        if user.get("banned_at"):
            await self._send(chat_id, "⛔ دسترسی حساب شما مسدود شده است. برای پیگیری از بخش پشتیبانی پیام بدهید.")
            return
        chat_type = str(chat.get("type") or "private")
        if chat_type != "private":
            text = str(message.get("text") or "")
            if text.startswith("/start"):
                await self._send(chat_id, "برای استفاده از ربات، گفتگوی خصوصی با ربات را باز کنید.")
            return
        role = await self.admin.role_for(user_id)
        if not role and not await self._check_membership(user_id, chat_id):
            return
        text = str(message.get("text") or "").strip()
        session = await self.db.get_session(user_id, chat_id)
        if session and session["action"].startswith("adm_"):
            await self.admin.handle_message(message, user_id, chat_id, session)
            return
        menu_buttons = {
            BTN_YT_SEARCH, BTN_YT_CHANNEL, BTN_TG_POSTS, BTN_WEB_SEARCH, BTN_READ_PAGE,
            BTN_URL_FILE, BTN_GITHUB, BTN_ACCOUNT, BTN_BUY, BTN_SUPPORT, BTN_ADMIN,
        }
        if text.startswith("/") or text in menu_buttons:
            if session:
                await self.db.clear_session(user_id, chat_id)
            if text.startswith("/"):
                await self._handle_command(text, user_id, chat_id, role)
            else:
                await self._handle_menu_button(text, user_id, chat_id, role)
            self._schedule_ad(user_id, chat_id, role)
            return
        if session:
            action = str(session["action"])
            if action in PROMPTS and not text:
                await self._send(chat_id, "لطفاً یک پیام متنی بفرستید یا /cancel را بزنید.")
                return
            if action == "buy_coupon" and not text:
                await self._send(chat_id, "لطفاً کد تخفیف را به‌صورت متنی بفرستید یا /cancel را بزنید.")
                return
            if action in PROMPTS or action in {"support_reply"}:
                await self.db.clear_session(user_id, chat_id)
                if text:
                    await self._handle_session_text(action, session.get("payload") or {}, text, user_id, chat_id, update_id)
                    self._schedule_ad(user_id, chat_id, role)
                return
            await self.db.clear_session(user_id, chat_id)
        if not text and (message.get("photo") or message.get("video") or message.get("document")):
            await self._send(chat_id, "برای استفاده از قابلیت‌ها یکی از دکمه‌های منو را انتخاب کنید.", self.main_keyboard(bool(role)))
            return
        await self._send(
            chat_id,
            "از دکمه‌های منوی زیر استفاده کنید یا /menu را بفرستید.",
            self.main_keyboard(bool(role)),
        )
        self._schedule_ad(user_id, chat_id, role)

    # --- Commands and reply menu ----------------------------------------
    async def _handle_command(self, text: str, user_id: int, chat_id: int, role: str | None) -> None:
        parts = text.split(maxsplit=1)
        command = parts[0].split("@")[0].lower()
        if command == "/start":
            user = await self.db.get_user(user_id) or {}
            name = str(user.get("first_name") or "").strip()
            greeting = f"👋 سلام {esc(name, 40)}!" if name else "👋 سلام!"
            welcome = (
                f"{greeting}\n"
                "به ربات جستجو و دانلود خوش آمدید.\n\n"
                "از منوی زیر می‌توانید ویدیوهای یوتیوب را جستجو و دانلود کنید، پست‌های کانال‌های تلگرام را ببینید، "
                "در وب و گیت‌هاب جستجو کنید، صفحه‌های وب را بخوانید و فایل از نشانی دانلود کنید.\n\n"
                "💎 دانلود فایل و ویدیو ویژه کاربران پریمیوم است."
            )
            await self._send(chat_id, welcome, self.main_keyboard(bool(role)))
        elif command == "/menu":
            await self._send(chat_id, "منوی اصلی:", self.main_keyboard(bool(role)))
        elif command == "/help":
            help_text = (
                "📖 <b>راهنمای ربات</b>\n\n"
                "🔍 <b>جستجوی یوتیوب:</b> جستجوی ویدیو همراه با تصویر بندانگشتی، سپس انتخاب کیفیت یا صوت با حجم تقریبی و دانلود.\n"
                "📺 <b>کانال یوتیوب:</b> جستجوی کانال، مشاهده ویدیوهای اخیر و کانال‌های پیشنهادی.\n"
                "📢 <b>پست‌های تلگرام:</b> خواندن آخرین پست‌های عمومی کانال‌های تلگرام همراه با متن، عکس و ویدیو (پریمیوم).\n"
                "🌐 <b>جستجوی وب:</b> جستجوی سریع وب و دریافت پیوندها و خلاصه نتایج.\n"
                "📄 <b>خواندن صفحه وب:</b> استخراج متن اصلی صفحه و ارسال فایل متنی.\n"
                "📥 <b>دانلود فایل لینک:</b> دانلود مستقیم فایل از نشانی عمومی (پریمیوم).\n"
                "🐙 <b>گیت‌هاب:</b> جستجوی مخزن، مشاهده فایل‌ها، دریافت آرشیو ZIP و فایل‌های نسخه‌ها (دانلود پریمیوم).\n"
                "💎 <b>اشتراک:</b> خرید و تمدید اشتراک از منوی «خرید اشتراک».\n"
                "🆘 <b>پشتیبانی:</b> ثبت تیکت و دریافت پاسخ در همین گفتگو.\n\n"
                "دستورها: /start /menu /status /buy /help /cancel"
            )
            await self._send(chat_id, help_text, self.main_keyboard(bool(role)))
        elif command == "/status":
            await self._show_status(user_id, chat_id, role)
        elif command == "/buy":
            await self.show_plans(chat_id)
        elif command == "/cancel":
            await self._send(chat_id, "عملیات جاری لغو شد.", self.main_keyboard(bool(role)))
        elif command == "/admin":
            await self.admin.handle_command(user_id, chat_id, role)
        else:
            await self._send(chat_id, "دستور شناخته نشد. از /menu استفاده کنید.", self.main_keyboard(bool(role)))

    async def _handle_menu_button(self, text: str, user_id: int, chat_id: int, role: str | None) -> None:
        if text == BTN_YT_SEARCH:
            await self._start_session(user_id, chat_id, "yt_search", PROMPTS["yt_search"])
        elif text == BTN_YT_CHANNEL:
            keyboard = ikb([
                [{"text": "🕘 ویدیوهای اخیر کانال", "callback_data": "ask:yt_channel_recent"}],
                [{"text": "🔎 جستجوی کانال", "callback_data": "ask:yt_channel_search"}],
                [{"text": "⭐ کانال‌های پیشنهادی", "callback_data": "menu:featured"}],
            ])
            await self._send(chat_id, "📺 <b>بخش کانال‌های یوتیوب</b>\n\nیکی از گزینه‌های زیر را انتخاب کنید:", keyboard)
        elif text == BTN_TG_POSTS:
            await self._start_session(user_id, chat_id, "tg_channel", PROMPTS["tg_channel"])
        elif text == BTN_WEB_SEARCH:
            await self._start_session(user_id, chat_id, "web_search", PROMPTS["web_search"])
        elif text == BTN_READ_PAGE:
            await self._start_session(user_id, chat_id, "read_page", PROMPTS["read_page"])
        elif text == BTN_URL_FILE:
            status = await self.quota.status(user_id)
            if not status["download_allowed"]:
                await self._send_quota_error(
                    chat_id,
                    QuotaError(
                        "دانلود فایل از نشانی ویژه کاربران پریمیوم است. با تهیه اشتراک از منوی «خرید اشتراک» فعالش کنید.",
                        code="premium_required",
                    ),
                )
                return
            await self._start_session(user_id, chat_id, "url_file", PROMPTS["url_file"])
        elif text == BTN_GITHUB:
            keyboard = ikb([
                [{"text": "🔎 جستجوی مخزن", "callback_data": "ask:gh_search"}],
                [{"text": "📦 مشاهده مخزن (owner/repo یا لینک)", "callback_data": "ask:gh_repo_input"}],
            ])
            await self._send(
                chat_id,
                "🐙 <b>بخش گیت‌هاب</b>\n\nمخزن موردنظر را جستجو یا مستقیم باز کنید:\n"
                "• مرور پوشه‌ها و فایل‌ها\n• دانلود آرشیو ZIP سورس\n• مشاهده نسخه‌ها و دانلود فایل‌های پیوست\n\n"
                "💎 دانلود ZIP و فایل‌های نسخه‌ها ویژه پریمیوم است.",
                keyboard,
            )
        elif text == BTN_ACCOUNT:
            await self._show_status(user_id, chat_id, role)
        elif text == BTN_BUY:
            await self.show_plans(chat_id)
        elif text == BTN_SUPPORT:
            keyboard = ikb([
                [{"text": "✍️ ثبت تیکت جدید", "callback_data": "ask:support_message"}],
                [{"text": "🎫 تیکت‌های من", "callback_data": "support:list"}],
            ])
            await self._send(chat_id, "🆘 <b>پشتیبانی</b>\n\nچطور می‌توانیم کمک کنیم؟", keyboard)
        elif text == BTN_ADMIN:
            await self.admin.handle_command(user_id, chat_id, role)

    async def _start_session(self, user_id: int, chat_id: int, action: str, prompt: str) -> None:
        await self.db.set_session(user_id, chat_id, action, {}, ttl=900)
        keyboard = ikb([[{"text": "❌ انصراف", "callback_data": "cancel:session"}]])
        await self._send(chat_id, prompt, keyboard)

    async def _handle_session_text(
        self, action: str, payload: dict[str, Any], text: str, user_id: int, chat_id: int, update_id: int | None
    ) -> None:
        text = text.strip()
        if len(text) > 2000:
            text = text[:2000]
        if action == "yt_search":
            await self._enqueue(user_id, chat_id, "youtube_search", {"query": text}, update_id)
        elif action == "yt_channel_search":
            await self._enqueue(user_id, chat_id, "youtube_channel_search", {"query": text}, update_id)
        elif action == "yt_channel_recent":
            await self._enqueue(user_id, chat_id, "youtube_channel_recent", {"channel": text}, update_id)
        elif action == "tg_channel":
            await self._enqueue(user_id, chat_id, "telegram_recent", {"channel": text}, update_id)
        elif action == "web_search":
            await self._enqueue(user_id, chat_id, "web_search", {"query": text}, update_id)
        elif action in {"read_page", "url_file"}:
            if not text.startswith(("http://", "https://")):
                await self._send(chat_id, "⚠️ نشانی باید با http:// یا https:// شروع شود. از منو دوباره تلاش کنید.")
                return
            kind = "webpage" if action == "read_page" else "url_file"
            await self._enqueue(user_id, chat_id, kind, {"url": text}, update_id)
        elif action == "gh_search":
            if not _looks_like_github_link(text):
                await self._enqueue(user_id, chat_id, "github_search", {"query": text}, update_id)
                return
            try:
                parsed = parse_github_input(text)
            except ServiceError as exc:
                await self._send(chat_id, f"⚠️ {esc(exc.message)}")
                return
            kind, args = _github_job_for(parsed)
            await self._enqueue(user_id, chat_id, kind, args, update_id)
        elif action == "gh_repo_input":
            try:
                parsed = parse_github_input(text)
            except ServiceError as exc:
                await self._send(chat_id, f"⚠️ {esc(exc.message)}")
                return
            kind, args = _github_job_for(parsed)
            await self._enqueue(user_id, chat_id, kind, args, update_id)
        elif action == "support_message":
            ticket_id = await self._create_ticket(user_id, text)
            await self._send(
                chat_id,
                f"✅ تیکت <b>#{ticket_id}</b> ثبت شد.\nپاسخ پشتیبانی در همین گفتگو برای شما ارسال می‌شود.",
                ikb([[{"text": "🎫 مشاهده تیکت", "callback_data": f"ticket:view:{ticket_id}"}]]),
            )
        elif action == "support_reply":
            ticket_id = int(payload.get("ticket_id") or 0)
            ok = await self._append_user_ticket_message(ticket_id, user_id, text)
            if ok:
                await self._send(chat_id, f"✅ پاسخ شما به تیکت <b>#{ticket_id}</b> ثبت شد.")
            else:
                await self._send(chat_id, "این تیکت بسته شده یا در دسترس نیست.")
        elif action == "buy_coupon":
            order_id = str(payload.get("order_id") or "")
            try:
                order = await self.quota.apply_coupon_to_order(order_id, user_id, text)
            except QuotaError as exc:
                await self._send(chat_id, f"⚠️ {esc(exc.message)}")
                return
            if order:
                await self._send_order_summary(chat_id, order)
            else:
                await self._send(chat_id, "سفارش پیدا نشد.")

    # --- Enqueue helper --------------------------------------------------
    async def _enqueue(
        self, user_id: int, chat_id: int, kind: str, args: dict[str, Any], source_update_id: int | None
    ) -> str | None:
        lane = "download" if kind in DOWNLOAD_KINDS else "metadata"
        try:
            job_id, created = await self.quota.admit_job(
                user_id=user_id, chat_id=chat_id, kind=kind, args=args, lane=lane,
                source_update_id=source_update_id,
            )
        except QuotaError as exc:
            await self._send_quota_error(chat_id, exc)
            return None
        if created:
            ack = (
                "⏳ درخواست شما ثبت شد و در صف پردازش قرار گرفت. نتیجه به‌زودی ارسال می‌شود."
                if lane == "download"
                else "⏳ درخواست شما در صف پردازش قرار گرفت…"
            )
            keyboard = ikb([[{"text": "⏹ لغو درخواست", "callback_data": f"job:cancel:{job_id}"}]])
            await self._send(chat_id, ack, keyboard)
            self.manager.notify()
        return job_id

    async def _send_quota_error(self, chat_id: int, exc: QuotaError) -> None:
        keyboard = None
        if exc.code in {"premium_required", "traffic_limit", "search_limit", "active_limit", "queue_full"}:
            keyboard = ikb([[{"text": "💎 خرید / تمدید اشتراک", "callback_data": "menu:buy"}]])
        await self._send(chat_id, f"⚠️ {esc(exc.message)}", keyboard)

    # --- Status and plans ------------------------------------------------
    async def _show_status(self, user_id: int, chat_id: int, role: str | None = None) -> None:
        status = await self.quota.status(user_id)
        if status["premium"]:
            used = int(status["premium_daily_used"])
            text = (
                "👤 <b>حساب من</b>\n\n"
                "💎 اشتراک پریمیوم: <b>فعال</b>\n"
                f"⏳ اعتبار تا: {format_tehran(status['premium_until'])}\n"
                f"📦 ترافیک امروز: {format_bytes(used)} از {int(status['premium_daily_mb']):,} مگابایت مصرف شده\n"
                f"📊 باقی‌مانده امروز: {format_bytes(status['remaining_bytes'])}\n"
                f"🔎 جستجو: نامحدود\n"
                f"🆔 شناسه کاربری: <code>{user_id}</code>"
            )
        else:
            left = status["search_left"] if status["search_left"] is not None else 0
            text = (
                "👤 <b>حساب من</b>\n\n"
                "🆓 حساب رایگان\n"
                f"🔎 جستجوی امروز: {status['search_used']} از {status['search_limit']} (باقی‌مانده: {left})\n"
                f"📦 ترافیک هدیه: {format_bytes(status['traffic_bytes'])}\n"
                f"📥 دانلود: {'فعال' if status['download_allowed'] else 'ویژه پریمیوم'}\n"
                f"🆔 شناسه کاربری: <code>{user_id}</code>"
            )
        rows: list[list[dict[str, Any] | None]] = [
            [{"text": "💎 خرید / تمدید اشتراک", "callback_data": "menu:buy"}],
            [{"text": "🔄 بروزرسانی", "callback_data": "menu:status"}],
        ]
        if role:
            rows.append([{"text": BTN_ADMIN, "callback_data": "adm:home"}])
        await self._send(chat_id, text, ikb(rows))

    async def show_plans(self, chat_id: int) -> None:
        plans = await self.db.fetchall("SELECT * FROM plans WHERE active=1 ORDER BY sort, id")
        if not plans:
            await self._send(chat_id, "در حال حاضر طرح فعالی برای خرید وجود ندارد.")
            return
        lines = ["💎 <b>اشتراک پریمیوم</b>\n"]
        rows: list[list[dict[str, Any] | None]] = []
        for plan in plans:
            lines.append(
                f"🔹 <b>{esc(plan['title'], 60)}</b>\n"
                f"   ⏳ {int(plan['days'])} روز • 📦 {int(plan['traffic_mb']):,} مگابایت ترافیک روزانه\n"
                f"   💳 {int(plan['price_irr']):,} ریال"
            )
            rows.append([{"text": f"خرید {plan['title']} — {int(plan['price_irr']):,} ریال"[:60], "callback_data": f"plan:{int(plan['id'])}"}])
        footer = (
            "\n\n✅ پرداخت از طریق درگاه امن بله انجام می‌شود و اشتراک بلافاصله پس از تأیید پرداخت فعال می‌شود."
            if self.config.payments_configured
            else "\n\n⚠️ درگاه پرداخت هنوز توسط مدیر پیکربندی نشده است."
        )
        await self._send(chat_id, "\n\n".join(lines) + footer, ikb(rows))

    async def _send_order_summary(self, chat_id: int, order: dict[str, Any]) -> None:
        lines = [
            "🧾 <b>پیش‌فاکتور اشتراک</b>\n",
            f"💎 طرح: {esc(order.get('plan_title') or '', 60)}",
            f"⏳ مدت: {order.get('days')} روز",
            f"📦 ترافیک روزانه: {int(order.get('traffic_mb') or 0):,} مگابایت",
        ]
        if order.get("coupon_code"):
            percent = order.get("discount_percent")
            extra = f" ({percent}٪ تخفیف)" if percent else ""
            lines.append(f"🏷 کد تخفیف: <code>{esc(order['coupon_code'], 24)}</code>{extra}")
        lines.append(f"\n💰 مبلغ قابل پرداخت: <b>{int(order.get('amount_irr') or 0):,} ریال</b>")
        order_id = str(order.get("id") or "")
        rows = [
            [{"text": f"💳 پرداخت {int(order.get('amount_irr') or 0):,} ریال", "callback_data": f"pay:{order_id}"}],
            [
                {"text": "🏷 کد تخفیف", "callback_data": f"coupon:{order_id}"},
                {"text": "❌ انصراف", "callback_data": f"ordercancel:{order_id}"},
            ],
        ]
        await self._send(chat_id, "\n".join(lines), ikb(rows))

    # --- Callback routing ------------------------------------------------
    async def _handle_callback(self, update: dict[str, Any]) -> None:
        cb = update["callback_query"]
        cb_id = str(cb.get("id") or "")
        from_user = cb.get("from") if isinstance(cb.get("from"), dict) else {}
        user_id = int(from_user.get("id") or 0)
        message = cb.get("message") if isinstance(cb.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = int(chat.get("id") or user_id)
        message_id = int(message.get("message_id") or 0)
        data = str(cb.get("data") or "")
        update_id = update.get("update_id") if isinstance(update.get("update_id"), int) else None

        async def answer(text: str | None = None, alert: bool = False) -> None:
            if not cb_id:
                return
            try:
                await self.api.answer_callback_query(cb_id, text=text, show_alert=alert)
            except BaleError as exc:
                log.debug("answerCallbackQuery failed: %s", exc)

        if not user_id:
            await answer()
            return
        cb_user = from_user
        user = await self.db.ensure_user(user_id, cb_user.get("username"), cb_user.get("first_name"))
        if user.get("banned_at"):
            await answer("دسترسی حساب شما مسدود شده است.", alert=True)
            return
        role = await self.admin.role_for(user_id)
        if data == "noop":
            await answer()
            return
        if data == "check:join":
            ok = await self._check_membership(user_id, chat_id, force=True)
            if ok:
                await answer("عضویت شما تأیید شد ✅")
                await self._send(chat_id, "✅ عضویت تأیید شد! منوی اصلی:", self.main_keyboard(bool(role)))
            else:
                await answer("هنوز عضویت شما در همه کانال‌ها تأیید نشده است.", alert=True)
            return
        if not role and not await self._check_membership(user_id, chat_id):
            await answer("ابتدا در کانال‌های اعلام‌شده عضو شوید.", alert=True)
            return
        if data.startswith("adm:"):
            await self.admin.handle_callback(update, cb, data, user_id, chat_id, message_id, answer, role)
            return
        try:
            if data.startswith("c:"):
                await self._handle_choice(update, data, user_id, chat_id, message_id, answer, update_id)
            elif data == "cancel:session":
                await self.db.clear_session(user_id, chat_id)
                await answer("لغو شد.")
                if message_id:
                    try:
                        await self.api.edit_message_text(chat_id, message_id, "عملیات لغو شد. از منو گزینه جدیدی انتخاب کنید.")
                    except BaleError:
                        pass
            elif data.startswith("ask:"):
                action = data.split(":", 1)[1]
                if action not in PROMPTS:
                    await answer("گزینه نامعتبر است.")
                    return
                await answer()
                await self._start_session(user_id, chat_id, action, PROMPTS[action])
            elif data == "menu:status":
                await answer()
                await self._show_status(user_id, chat_id, role)
            elif data == "menu:buy":
                await answer()
                await self.show_plans(chat_id)
            elif data == "menu:featured":
                await answer()
                await self._show_featured(chat_id)
            elif data.startswith("plan:"):
                await self._handle_plan_select(data, user_id, chat_id, answer)
            elif data.startswith("coupon:"):
                order_id = data.split(":", 1)[1]
                order = await self.quota.get_order(order_id)
                if not order or int(order["user_id"]) != user_id or order["status"] != "pending":
                    await answer("این سفارش قابل ویرایش نیست.", alert=True)
                    return
                await self.db.set_session(user_id, chat_id, "buy_coupon", {"order_id": order_id}, ttl=600)
                await answer()
                await self._send(
                    chat_id, PROMPTS["buy_coupon"],
                    ikb([[{"text": "❌ انصراف", "callback_data": "cancel:session"}]]),
                )
            elif data.startswith("pay:"):
                await self._handle_pay(data.split(":", 1)[1], user_id, chat_id, answer)
            elif data.startswith("ordercancel:"):
                order_id = data.split(":", 1)[1]
                await self.quota.cancel_order(order_id, user_id)
                await answer("سفارش لغو شد.")
                if message_id:
                    try:
                        await self.api.edit_message_text(chat_id, message_id, "❌ سفارش لغو شد.")
                    except BaleError:
                        pass
            elif data.startswith("job:cancel:"):
                job_id = data.split(":", 2)[2]
                result = await self.manager.cancel_job(job_id, user_id)
                await answer(result, alert=False)
            elif data == "support:list":
                await answer()
                await self._show_user_tickets(user_id, chat_id)
            elif data.startswith("ticket:view:"):
                ticket_id = int(data.rsplit(":", 1)[1])
                await answer()
                await self._show_ticket(user_id, chat_id, ticket_id)
            elif data.startswith("ticket:reply:"):
                ticket_id = int(data.rsplit(":", 1)[1])
                ticket = await self.db.fetchone("SELECT * FROM tickets WHERE id=? AND user_id=?", (ticket_id, user_id))
                if not ticket or ticket["status"] != "open":
                    await answer("این تیکت بسته شده یا در دسترس نیست.", alert=True)
                    return
                await self.db.set_session(user_id, chat_id, "support_reply", {"ticket_id": ticket_id}, ttl=900)
                await answer()
                await self._send(
                    chat_id, f"✍️ پاسخ خود را برای تیکت <b>#{ticket_id}</b> بنویسید:",
                    ikb([[{"text": "❌ انصراف", "callback_data": "cancel:session"}]]),
                )
            else:
                await answer("این دکمه دیگر معتبر نیست.")
                return
        except Exception:  # noqa: BLE001
            log.exception("callback handling failed for %s", data)
            try:
                await answer("خطایی رخ داد. دوباره تلاش کنید.", alert=True)
            except Exception:  # pragma: no cover
                pass
            return
        self._schedule_ad(user_id, chat_id, role)

    async def _handle_choice(
        self,
        update: dict[str, Any],
        data: str,
        user_id: int,
        chat_id: int,
        message_id: int,
        answer: Any,
        update_id: int | None,
    ) -> None:
        parts = data.split(":", 2)
        if len(parts) < 3:
            await answer("دکمه نامعتبر است.")
            return
        choice_id, action = parts[1], parts[2]
        choice = await self.db.get_choice(choice_id, user_id=user_id, chat_id=chat_id)
        if not choice:
            await answer("این دکمه منقضی شده است. لطفاً دوباره جستجو کنید.", alert=True)
            return
        kind = choice["kind"]
        payload = choice["payload"]
        if kind.startswith("adm_"):
            role = await self.admin.role_for(user_id)
            if not role:
                await answer("دسترسی ندارید.", alert=True)
                return
            await self.admin.handle_choice(update, choice, action, user_id, chat_id, message_id, answer, role)
            return
        if kind == "yt_video" and action == "fmt":
            await answer("در حال دریافت کیفیت‌ها…")
            await self._enqueue(user_id, chat_id, "youtube_formats", {"url": payload.get("url")}, update_id)
        elif kind == "yt_search" and action == "page":
            await answer("در حال دریافت صفحه…")
            await self._enqueue(
                user_id, chat_id, "youtube_search_page",
                {"query": payload.get("query"), "page": payload.get("page")}, update_id,
            )
        elif kind == "yt_channel_search" and action == "page":
            await answer("در حال دریافت صفحه…")
            await self._enqueue(
                user_id, chat_id, "youtube_channel_search_page",
                {"query": payload.get("query"), "page": payload.get("page")}, update_id,
            )
        elif kind == "yt_channel" and action == "page":
            await answer("در حال دریافت صفحه…")
            await self._enqueue(
                user_id, chat_id, "youtube_channel_recent_page",
                {"channel": payload.get("url"), "page": payload.get("page")}, update_id,
            )
        elif kind == "yt_channel" and action == "recent":
            await answer("در حال دریافت ویدیوهای اخیر…")
            await self._enqueue(user_id, chat_id, "youtube_channel_recent", {"channel": payload.get("url")}, update_id)
        elif kind == "yt_format" and action == "dl":
            await answer("در حال ثبت دانلود…")
            await self._enqueue(user_id, chat_id, "youtube_download", dict(payload), update_id)
        elif kind == "gh_repo" and action == "open":
            await answer()
            await self._enqueue(user_id, chat_id, "github_repo", {"repo": payload.get("repo")}, update_id)
        elif kind == "gh_repo" and action == "zip":
            await answer("دانلود آرشیو در صف قرار گرفت.")
            await self._enqueue(user_id, chat_id, "github_zip", {"repo": payload.get("repo")}, update_id)
        elif kind == "gh_repo" and action == "releases":
            await answer()
            await self._enqueue(user_id, chat_id, "github_releases", {"repo": payload.get("repo")}, update_id)
        elif kind == "gh_release" and action == "open":
            await answer()
            await self._enqueue(
                user_id, chat_id, "github_release",
                {"repo": payload.get("repo"), "tag": payload.get("tag")}, update_id,
            )
        elif kind == "gh_browse" and action == "open":
            await answer()
            await self._enqueue(
                user_id, chat_id, "github_browse",
                {"repo": payload.get("repo"), "path": payload.get("path") or ""}, update_id,
            )
        elif kind == "gh_asset" and action == "dl":
            await answer("دانلود فایل در صف قرار گرفت.")
            await self._enqueue(user_id, chat_id, "github_asset", dict(payload), update_id)
        else:
            await answer("این گزینه معتبر نیست.", alert=True)

    async def _handle_plan_select(self, data: str, user_id: int, chat_id: int, answer: Any) -> None:
        try:
            plan_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            await answer("طرح نامعتبر است.", alert=True)
            return
        try:
            order = await self.quota.create_order(user_id, plan_id)
        except QuotaError as exc:
            await answer(exc.message, alert=True)
            return
        await answer()
        await self._send_order_summary(chat_id, order)

    async def _handle_pay(self, order_id: str, user_id: int, chat_id: int, answer: Any) -> None:
        order = await self.quota.get_order(order_id)
        if order is None or int(order["user_id"]) != user_id:
            await answer("سفارش پیدا نشد.", alert=True)
            return
        if order["status"] != "pending":
            await answer("این سفارش دیگر قابل پرداخت نیست.", alert=True)
            return
        if not self.config.payments_configured:
            await answer("درگاه پرداخت هنوز پیکربندی نشده است.", alert=True)
            return
        ok = await self.payments.send_invoice_for_order(chat_id, order)
        if ok:
            await answer("فاکتور پرداخت ارسال شد.")
        else:
            await answer("ارسال فاکتور پرداخت ناموفق بود. کمی بعد دوباره تلاش کنید.", alert=True)

    # --- Featured, support ----------------------------------------------
    async def _show_featured(self, chat_id: int) -> None:
        channels = await self.db.fetchall(
            "SELECT * FROM channels WHERE kind='featured' AND enabled=1 ORDER BY position, id"
        )
        if not channels:
            await self._send(chat_id, "هنوز کانال پیشنهادی ثبت نشده است.")
            return
        rows: list[list[dict[str, Any] | None]] = []
        for channel in channels:
            url = safe_url(channel.get("url"))
            if not url:
                ref = str(channel.get("ref") or "")
                if ref.startswith("@") and len(ref) > 1:
                    url = f"https://ble.ir/{ref[1:]}"
            rows.append([url_button(str(channel.get("title") or channel.get("ref") or "کانال"), url)])
        await self._send(chat_id, "⭐ <b>کانال‌های پیشنهادی</b>\n\nبرای مشاهده روی نام کانال بزنید:", ikb(rows))

    async def _create_ticket(self, user_id: int, text: str) -> int:
        from .util import iso

        now = iso()
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "INSERT INTO tickets(user_id, status, created_at, updated_at) VALUES(?, 'open', ?, ?)",
                (user_id, now, now),
            )
            ticket_id = int(cursor.lastrowid or 0)
            await cursor.close()
            await conn.execute(
                "INSERT INTO ticket_messages(ticket_id, sender_role, sender_id, text, created_at) VALUES(?, 'user', ?, ?, ?)",
                (ticket_id, user_id, text[:3000], now),
            )
        return ticket_id

    async def _append_user_ticket_message(self, ticket_id: int, user_id: int, text: str) -> bool:
        from .util import iso

        now = iso()
        async with self.db.tx() as conn:
            cursor = await conn.execute(
                "SELECT status FROM tickets WHERE id=? AND user_id=?", (ticket_id, user_id)
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None or row["status"] != "open":
                return False
            await conn.execute(
                "INSERT INTO ticket_messages(ticket_id, sender_role, sender_id, text, created_at) VALUES(?, 'user', ?, ?, ?)",
                (ticket_id, user_id, text[:3000], now),
            )
            await conn.execute("UPDATE tickets SET updated_at=? WHERE id=?", (now, ticket_id))
        return True

    async def _show_user_tickets(self, user_id: int, chat_id: int) -> None:
        tickets = await self.db.fetchall(
            "SELECT * FROM tickets WHERE user_id=? ORDER BY id DESC LIMIT 6", (user_id,)
        )
        if not tickets:
            await self._send(chat_id, "هنوز تیکتی ثبت نکرده‌اید.")
            return
        rows: list[list[dict[str, Any] | None]] = []
        for ticket in tickets:
            icon = "🟢" if ticket["status"] == "open" else "⚪️"
            rows.append([{
                "text": f"{icon} تیکت #{int(ticket['id'])} — {format_tehran(ticket['updated_at'])}"[:60],
                "callback_data": f"ticket:view:{int(ticket['id'])}",
            }])
        await self._send(chat_id, "🎫 <b>تیکت‌های شما</b>\nبرای مشاهده گفتگو انتخاب کنید:", ikb(rows))

    async def _show_ticket(self, user_id: int, chat_id: int, ticket_id: int) -> None:
        ticket = await self.db.fetchone("SELECT * FROM tickets WHERE id=? AND user_id=?", (ticket_id, user_id))
        if ticket is None:
            await self._send(chat_id, "تیکت پیدا نشد.")
            return
        messages = await self.db.fetchall(
            "SELECT * FROM ticket_messages WHERE ticket_id=? ORDER BY id DESC LIMIT 12", (ticket_id,)
        )
        messages.reverse()
        lines = [f"🎫 <b>تیکت #{ticket_id}</b> — وضعیت: {'باز' if ticket['status'] == 'open' else 'بسته'}\n"]
        for entry in messages:
            who = "👤 شما" if entry["sender_role"] == "user" else "🛠 پشتیبانی"
            lines.append(f"<b>{who}</b> • {format_tehran(entry['created_at'])}\n{esc(entry['text'], 1500)}")
        rows: list[list[dict[str, Any] | None]] = []
        if ticket["status"] == "open":
            rows.append([{"text": "✍️ پاسخ", "callback_data": f"ticket:reply:{ticket_id}"}])
        await self._send(chat_id, "\n\n".join(lines), ikb(rows) if rows else None)
