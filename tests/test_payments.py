from __future__ import annotations

from typing import Any

from bale_bot.payments import PaymentService
from bale_bot.quota import QuotaService
from bale_bot.storage import Database


class FakeBackups:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls = 0

    async def critical_checkpoint(self, *, timeout: float = 8.0) -> bool:
        self.calls += 1
        return self.ok


class FakeDelivery:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_text(self, chat_id: int, text: str, keyboard: Any = None) -> None:
        self.sent.append((chat_id, text))


async def _order(db: Database, quota: QuotaService, user_id: int = 500) -> dict[str, Any]:
    plan = await db.fetchone("SELECT * FROM plans WHERE active=1 ORDER BY id LIMIT 1")
    assert plan is not None
    return await quota.create_order(user_id, plan["id"])


def _service(api, config, db: Database, quota: QuotaService, backups: FakeBackups, delivery: FakeDelivery) -> PaymentService:
    return PaymentService(api, config, db, quota, backups, delivery)


async def test_precheckout_rejects_invalid_orders(db: Database, fake_api, make_config, tmp_path) -> None:
    quota = QuotaService(db)
    backups = FakeBackups()
    delivery = FakeDelivery()
    config = make_config()
    service = _service(fake_api, config, db, quota, backups, delivery)
    order = await _order(db, quota)

    await service.handle_pre_checkout({"id": "q1", "invoice_payload": "bogus", "total_amount": order["amount_irr"], "currency": "IRR", "from": {"id": 500}})
    await service.handle_pre_checkout({"id": "q2", "invoice_payload": order["payload"], "total_amount": order["amount_irr"] - 1, "currency": "IRR", "from": {"id": 500}})
    await service.handle_pre_checkout({"id": "q3", "invoice_payload": order["payload"], "total_amount": order["amount_irr"], "currency": "USD", "from": {"id": 500}})
    await service.handle_pre_checkout({"id": "q4", "invoice_payload": order["payload"], "total_amount": order["amount_irr"], "currency": "IRR", "from": {"id": 999}})
    answers = [payload for name, payload in fake_api.calls if name == "answer_pre_checkout_query"]
    assert [a["ok"] for a in answers] == [False, False, False, False]
    assert all(a["error"] for a in answers)
    assert backups.calls == 0
    rejected = await db.fetchall("SELECT * FROM audit WHERE action='payment.precheckout_rejected'")
    assert len(rejected) == 4


async def test_precheckout_fails_closed_when_checkpoint_fails(db: Database, fake_api, make_config, tmp_path) -> None:
    quota = QuotaService(db)
    backups = FakeBackups(ok=False)
    delivery = FakeDelivery()
    config = make_config(backup_repository="owner/bot", backup_token="tok")
    service = _service(fake_api, config, db, quota, backups, delivery)
    order = await _order(db, quota)
    query = {
        "id": "q-ok",
        "invoice_payload": order["payload"],
        "total_amount": order["amount_irr"],
        "currency": "IRR",
        "from": {"id": 500},
    }
    await service.handle_pre_checkout(query)
    answers = [payload for name, payload in fake_api.calls if name == "answer_pre_checkout_query"]
    assert len(answers) == 1 and answers[0]["ok"] is False
    assert backups.calls == 1
    stored = await quota.get_order(order["id"])
    assert stored is not None and stored["status"] == "pending"
    ok_audit = await db.fetchone("SELECT * FROM audit WHERE action='payment.precheckout_ok'")
    assert ok_audit is None

    backups.ok = True
    await service.handle_pre_checkout(dict(query, id="q-ok-2"))
    answers = [payload for name, payload in fake_api.calls if name == "answer_pre_checkout_query"]
    assert answers[-1]["ok"] is True and backups.calls == 2
    stored = await quota.get_order(order["id"])
    assert stored is not None and stored["precheckout_tx_id"] == "q-ok-2"
    ok_audit = await db.fetchone("SELECT * FROM audit WHERE action='payment.precheckout_ok'")
    assert ok_audit is not None


async def test_precheckout_without_backups_does_not_require_checkpoint(db: Database, fake_api, make_config) -> None:
    quota = QuotaService(db)
    backups = FakeBackups(ok=False)
    delivery = FakeDelivery()
    config = make_config()
    service = _service(fake_api, config, db, quota, backups, delivery)
    order = await _order(db, quota)
    await service.handle_pre_checkout(
        {"id": "q1", "invoice_payload": order["payload"], "total_amount": order["amount_irr"], "currency": "IRR", "from": {"id": 500}}
    )
    answers = [payload for name, payload in fake_api.calls if name == "answer_pre_checkout_query"]
    assert answers == [{"id": "q1", "ok": True, "error": None}]
    assert backups.calls == 0


async def test_successful_payment_activation_replay_and_duplicate(db: Database, fake_api, make_config) -> None:
    quota = QuotaService(db)
    backups = FakeBackups()
    delivery = FakeDelivery()
    config = make_config(owners=frozenset({42}), backup_repository="owner/bot", backup_token="tok")
    service = _service(fake_api, config, db, quota, backups, delivery)
    await db.sync_owners(frozenset({42}))
    order = await _order(db, quota)

    payment = {
        "invoice_payload": order["payload"],
        "telegram_payment_charge_id": "chg-1",
        "provider_payment_charge_id": "prov-1",
        "total_amount": order["amount_irr"],
        "currency": "IRR",
    }
    message = {"successful_payment": payment, "chat": {"id": 500}}
    await service.handle_successful_payment(message, 500)
    assert await quota.premium_active(500) is True
    assert backups.calls == 1
    assert len(delivery.sent) == 1 and delivery.sent[0][0] == 500 and "موفقیت" in delivery.sent[0][1]
    activated = await db.fetchone("SELECT * FROM audit WHERE action='payment.activated'")
    assert activated is not None

    # replay of the exact same charge: no new notification, no new audit, no new checkpoint
    await service.handle_successful_payment(message, 500)
    assert backups.calls == 1
    assert len(delivery.sent) == 1
    assert len(await db.fetchall("SELECT * FROM audit WHERE action='payment.activated'")) == 1

    # different charge against an already-paid order: owners are alerted, nothing activated
    dup_message = {"successful_payment": dict(payment, telegram_payment_charge_id="chg-2"), "chat": {"id": 500}}
    await service.handle_successful_payment(dup_message, 500)
    assert backups.calls == 1
    owner_alerts = [text for target, text in delivery.sent if target == 42]
    assert len(owner_alerts) == 1 and "تکراری" in owner_alerts[0]
    assert await db.fetchone("SELECT * FROM audit WHERE action='payment.duplicate_charge'") is not None

    # unknown payload: nothing activated, owners alerted
    unknown = {"successful_payment": dict(payment, invoice_payload="ord:unknown"), "chat": {"id": 501}}
    await service.handle_successful_payment(unknown, 501)
    owner_alerts = [text for target, text in delivery.sent if target == 42]
    assert len(owner_alerts) == 2 and "نامشخص" in owner_alerts[1]
    assert await quota.premium_active(501) is False


async def test_reconcile_order_paths(db: Database, fake_api, make_config) -> None:
    quota = QuotaService(db)
    backups = FakeBackups()
    delivery = FakeDelivery()
    config = make_config(backup_repository="owner/bot", backup_token="tok")
    service = _service(fake_api, config, db, quota, backups, delivery)
    order = await _order(db, quota)
    await quota.mark_precheckout(order["payload"], "tx-123")

    fake_api.inquire_result = {"status": "pending"}
    assert "pending" in await service.reconcile_order(order["id"], 42)
    assert await quota.premium_active(500) is False

    fake_api.inquire_result = {"status": "success", "user_id": 999, "amount": order["amount_irr"]}
    assert "شناسه کاربر" in await service.reconcile_order(order["id"], 42)
    assert await quota.premium_active(500) is False

    fake_api.inquire_result = {"status": "success", "user_id": 500, "amount": 1}
    assert "مبلغ" in await service.reconcile_order(order["id"], 42)
    assert await quota.premium_active(500) is False

    fake_api.inquire_result = {"status": "success", "user_id": 500, "amount": order["amount_irr"]}
    assert "فعال شد" in await service.reconcile_order(order["id"], 42)
    assert await quota.premium_active(500) is True
    assert backups.calls == 1
    assert any(target == 500 and "موفقیت" in text for target, text in delivery.sent)
    assert await db.fetchone("SELECT * FROM audit WHERE action='payment.reconciled'") is not None

    # a paid order is never re-activated
    assert "قبلاً" in await service.reconcile_order(order["id"], 42)


async def test_manual_activation_and_cancel_order(db: Database, fake_api, make_config) -> None:
    quota = QuotaService(db)
    backups = FakeBackups()
    delivery = FakeDelivery()
    config = make_config()
    service = _service(fake_api, config, db, quota, backups, delivery)
    order = await _order(db, quota)
    message = await service.manual_activate(order["id"], 42)
    assert "فعال شد" in message
    assert await quota.premium_active(500) is True
    assert "قبلاً" in await service.manual_activate(order["id"], 42)

    other = await _order(db, quota, user_id=600)
    await quota.cancel_order(other["id"], 999)
    assert (await quota.get_order(other["id"]))["status"] == "pending"
    await quota.cancel_order(other["id"], 600)
    assert (await quota.get_order(other["id"]))["status"] == "cancelled"
    assert "قابل استعلام نیست" in await service.reconcile_order(other["id"], 42) or "وضعیت" in await service.reconcile_order(other["id"], 42)
