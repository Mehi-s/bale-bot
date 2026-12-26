from __future__ import annotations

import logging
from typing import Any

from .api import BaleAPI, BaleError
from .backups import BackupManager
from .config import Config
from .delivery import Delivery, DeliveryError
from .quota import QuotaService
from .storage import Database
from .util import esc, format_tehran

log = logging.getLogger("bale_bot.payments")
SUCCESS_STATES = {"success", "successful", "paid", "completed", "done", "confirmed", "ok", "settled"}


class PaymentService:
    def __init__(
        self,
        api: BaleAPI,
        config: Config,
        db: Database,
        quota: QuotaService,
        backups: BackupManager,
        delivery: Delivery,
    ) -> None:
        self.api = api
        self.config = config
        self.db = db
        self.quota = quota
        self.backups = backups
        self.delivery = delivery

    async def send_invoice_for_order(self, chat_id: int, order: dict[str, Any]) -> bool:
        if not self.config.payments_configured:
            return False
        try:
            await self.api.send_invoice(
                chat_id,
                title=f"اشتراک پریمیوم — {order['plan_title']}"[:255],
                description=(
                    f"{order['days']} روز اشتراک پریمیوم با {order['traffic_mb']} مگابایت ترافیک دانلود روزانه. "
                    "دانلود نامحدود نیست و تابع سقف ترافیک روزانه است."
                ),
                payload=order["payload"],
                provider_token=self.config.payment_provider_token or "",
                currency="IRR",
                prices=[{"label": order["plan_title"][:100], "amount": int(order["amount_irr"])}],
            )
            return True
        except BaleError as exc:
            log.warning("sendInvoice failed for order %s: %s", order["id"], exc)
            return False

    async def handle_pre_checkout(self, query: dict[str, Any]) -> None:
        qid = str(query.get("id") or "")
        payload = str(query.get("invoice_payload") or "")
        currency = str(query.get("currency") or "")
        try:
            amount = int(query.get("total_amount") or 0)
        except (TypeError, ValueError):
            amount = 0
        from_user = query.get("from") if isinstance(query.get("from"), dict) else {}
        user_id = int(from_user.get("id") or 0)
        order = await self.db.fetchone("SELECT * FROM orders WHERE payload=?", (payload,))
        valid = bool(
            order
            and user_id
            and int(order["user_id"]) == user_id
            and order["status"] == "pending"
            and amount == int(order["amount_irr"])
            and currency == order["currency"]
        )
        if not valid:
            reason = "سفارش معتبر نیست یا قبلاً پردازش شده است."
            await self._answer(qid, False, reason)
            await self.db.audit(user_id or 0, "payment.precheckout_rejected", payload[:20], amount=amount, currency=currency)
            return
        try:
            await self.quota.mark_precheckout(payload, qid)
        except Exception:  # noqa: BLE001
            log.exception("could not persist precheckout id")
            await self._answer(qid, False, "ثبت موقت سفارش ناموفق بود. لطفاً دوباره تلاش کنید.")
            return
        if self.config.backups_configured:
            ok = await self.backups.critical_checkpoint(timeout=6.0)
            if not ok:
                await self._answer(qid, False, "امکان ثبت امن سفارش در حال حاضر وجود ندارد. کمی بعد دوباره تلاش کنید.")
                return
        await self._answer(qid, True)
        await self.db.audit(user_id, "payment.precheckout_ok", str(order["id"]), amount=amount, currency=currency)

    async def _answer(self, qid: str, ok: bool, message: str | None = None) -> None:
        if not qid:
            return
        try:
            await self.api.answer_pre_checkout_query(qid, ok, message)
        except BaleError as exc:
            log.error("answerPreCheckoutQuery failed: %s", exc)

    async def handle_successful_payment(self, message: dict[str, Any], user_id: int) -> None:
        payment = message.get("successful_payment")
        if not isinstance(payment, dict):
            return
        activated, result = await self.quota.activate_payment(payment, source="invoice")
        if activated and result:
            order = result.get("order", result)
            if "ends_at" in result:
                if self.config.backups_configured:
                    if not await self.backups.critical_checkpoint(timeout=10.0):
                        log.warning("post-payment critical checkpoint failed; update remains durable in inbox")
                await self.db.audit(
                    user_id, "payment.activated", str(order.get("id")),
                    amount=order.get("amount_irr"), charge=payment.get("telegram_payment_charge_id"),
                )
                await self._notify_activated(message.get("chat", {}).get("id", user_id), result)
            else:
                log.info("duplicate successful_payment replay for order %s", order.get("id"))
            return
        order = result
        if order and order.get("status") == "paid":
            await self.db.audit(
                user_id, "payment.duplicate_charge", str(order.get("id")),
                charge=payment.get("telegram_payment_charge_id"),
            )
            await self._alert_owners(
                f"⚠️ پرداخت تکراری برای سفارش {order.get('id')} شناسایی شد. کاربر: {user_id} — "
                f"شارژ جدید: {payment.get('telegram_payment_charge_id')}. بررسی و در صورت نیاز بازپرداخت دستی لازم است."
            )
            return
        await self.db.audit(
            user_id or 0, "payment.unmatched", str(payment.get("invoice_payload") or "")[:20],
            charge=payment.get("telegram_payment_charge_id"), amount=payment.get("total_amount"),
            currency=payment.get("currency"),
        )
        await self._alert_owners(
            f"⚠️ پرداخت نامشخص دریافت شد (کاربر {user_id}، مبلغ {payment.get('total_amount')} {payment.get('currency')}). "
            "هیچ اشتراکی به‌صورت خودکار فعال نشد؛ سفارش و تراکنش را بررسی کنید."
        )

    async def _notify_activated(self, chat_id: int, result: dict[str, Any]) -> None:
        order = result.get("order", {})
        text = (
            "✅ <b>پرداخت شما با موفقیت انجام شد.</b>\n\n"
            f"🧾 سفارش: <code>{esc(order.get('id', ''), 30)}</code>\n"
            f"💎 طرح: {esc(order.get('plan_title', ''), 60)}\n"
            f"📅 مدت: {result.get('days')} روز\n"
            f"📦 ترافیک روزانه: {int(result.get('traffic_mb') or 0):,} مگابایت\n"
            f"⏳ اعتبار تا: {format_tehran(result.get('ends_at'))}\n\n"
            "هم‌اکنون می‌توانید از دانلود ویدیو و فایل استفاده کنید."
        )
        try:
            await self.delivery.send_text(chat_id, text)
        except DeliveryError:
            log.warning("could not notify user about activation")

    async def _alert_owners(self, text: str) -> None:
        rows = await self.db.fetchall("SELECT user_id FROM admin_members WHERE role='owner'")
        targets = {int(row["user_id"]) for row in rows} | set(self.config.owners)
        for owner in targets:
            try:
                await self.delivery.send_text(owner, text)
            except DeliveryError:
                continue

    async def reconcile_order(self, order_id: str, actor_id: int) -> str:
        order = await self.quota.get_order(order_id)
        if order is None:
            return "سفارش پیدا نشد."
        if order["status"] == "paid":
            return f"این سفارش قبلاً پرداخت شده است (شارژ: {order['telegram_charge_id']})."
        if order["status"] != "pending":
            return f"وضعیت سفارش «{order['status']}» است و قابل استعلام نیست."
        tx_id = str(order.get("precheckout_tx_id") or order.get("provider_charge_id") or "")
        if not tx_id:
            return "سفارش شناسه تراکنش برای استعلام ندارد. اگر پرداخت انجام شده، از «تأیید دستی» با احتیاط استفاده کنید."
        try:
            result = await self.api.inquire_transaction(tx_id)
        except BaleError as exc:
            return f"استعلام از بله ناموفق بود: {exc.description[:150]}"
        info = result if isinstance(result, dict) else {}
        state = str(info.get("status") or info.get("state") or info.get("transaction_status") or "").strip().lower()
        if state not in SUCCESS_STATES:
            await self.db.audit(actor_id, "payment.inquire_pending", order_id, state=state[:40])
            return f"نتیجه استعلام: وضعیت «{state or 'نامشخص'}» — هنوز پرداخت قطعی نیست. سفارش به‌حال pending ماند."
        returned_user = info.get("user_id") or info.get("userId") or info.get("userID")
        returned_amount = info.get("amount") or info.get("total_amount") or info.get("totalAmount")
        if returned_user is not None and str(returned_user) != str(order["user_id"]):
            return "استعلام انجام شد اما شناسه کاربر با سفارش هم‌خوانی ندارد؛ فعال‌سازی خودکار انجام نشد."
        if returned_amount is not None:
            try:
                if int(returned_amount) != int(order["amount_irr"]):
                    return "استعلام انجام شد اما مبلغ با سفارش هم‌خوانی ندارد؛ فعال‌سازی خودکار انجام نشد."
            except (TypeError, ValueError):
                return "مبلغ استعلام‌شده قابل تفسیر نبود؛ فعال‌سازی خودکار انجام نشد."
        activated, results = await self.quota.activate_order_by_id(order_id, f"inquiry:{tx_id}:{order_id}")
        if activated and results:
            ref = f"inquiry:{tx_id}:{order_id}"
            await self.db.audit(actor_id, "payment.reconciled", order_id, reference=ref)
            if self.config.backups_configured:
                await self.backups.critical_checkpoint(timeout=10.0)
            await self._notify_activated(int(order["user_id"]), results)
            return "پرداخت تأیید و اشتراک فعال شد."
        return "فعال‌سازی انجام نشد؛ سفارش را بررسی کنید."

    async def manual_activate(self, order_id: str, actor_id: int) -> str:
        order = await self.quota.get_order(order_id)
        if order is None:
            return "سفارش پیدا نشد."
        if order["status"] == "paid":
            return "این سفارش قبلاً پرداخت شده است."
        activated, results = await self.quota.activate_order_by_id(order_id, f"manual:{actor_id}:{order_id}")
        if not activated or not results:
            return "فعال‌سازی دستی ناموفق بود."
        await self.db.audit(actor_id, "payment.manual_activated", order_id, user_id=order["user_id"], amount=order["amount_irr"])
        if self.config.backups_configured:
            await self.backups.critical_checkpoint(timeout=10.0)
        await self._notify_activated(int(order["user_id"]), results)
        return f"اشتراک برای کاربر {order['user_id']} فعال شد (تا {format_tehran(results.get('ends_at'))})."
