from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from bale_bot.config import Config  # noqa: E402
from bale_bot.storage import Database  # noqa: E402


@pytest.fixture
def fernet_key() -> str:
    return Fernet.generate_key().decode("ascii")


def build_config(tmp_path: Path, key: str, **overrides: object) -> Config:
    values: dict[str, object] = {
        "bot_token": "123456:TESTTOKEN",
        "owners": frozenset({900001}),
        "state_key": key,
        "state_path": tmp_path / "state.db",
        "temp_root": tmp_path / "tmp",
        "restore_flag_path": tmp_path / "checkpoint" / "restore.flag",
        "segment_seconds": 3000,
    }
    values.update(overrides)
    return Config(**values)  # type: ignore[arg-type]


@pytest.fixture
def make_config(tmp_path: Path, fernet_key: str):
    def factory(**overrides: object) -> Config:
        return build_config(tmp_path, fernet_key, **overrides)

    return factory


@pytest.fixture
async def db(tmp_path: Path):
    database = Database(tmp_path / "state.db")
    await database.connect()
    yield database
    await database.close()


class FakeAPI:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.failures: dict[str, Exception] = {}
        self.next_message_id = 1000

    async def call(self, method: str, payload: dict | None = None):
        if method in self.failures:
            raise self.failures[method]
        self.calls.append((method, dict(payload or {})))
        return {}

    async def send_message(self, chat_id: int, text: str, **kwargs):
        self.calls.append(("send_message", {"chat_id": chat_id, "text": text, **kwargs}))
        self.next_message_id += 1
        return {"message_id": self.next_message_id}

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, **kwargs):
        self.calls.append(("edit_message_text", {"chat_id": chat_id, "message_id": message_id, "text": text, **kwargs}))
        return {"message_id": message_id}

    async def delete_message(self, chat_id: int, message_id: int):
        self.calls.append(("delete_message", {"chat_id": chat_id, "message_id": message_id}))
        return True

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None, show_alert: bool = False):
        self.calls.append(("answer_callback_query", {"id": callback_query_id, "text": text, "show_alert": show_alert}))
        return True

    async def send_chat_action(self, chat_id: int, action: str = "typing"):
        self.calls.append(("send_chat_action", {"chat_id": chat_id, "action": action}))
        return True

    async def send_photo(self, chat_id: int, photo, caption: str = "", **kwargs):
        self.calls.append(("send_photo", {"chat_id": chat_id, "caption": caption, **kwargs}))
        return {"message_id": 1}

    async def send_document(self, chat_id: int, document, caption: str = "", **kwargs):
        self.calls.append(("send_document", {"chat_id": chat_id, "caption": caption, **kwargs}))
        return {"message_id": 1}

    async def set_my_commands(self, commands):
        self.calls.append(("set_my_commands", {"commands": list(commands)}))
        return True

    async def get_me(self):
        return {"id": 1, "username": "test_bot"}

    async def send_invoice(self, chat_id: int, **kwargs):
        self.calls.append(("send_invoice", {"chat_id": chat_id, **kwargs}))
        return {"message_id": 1}

    async def answer_pre_checkout_query(self, pre_checkout_query_id: str, ok: bool, error_message: str | None = None):
        self.calls.append(("answer_pre_checkout_query", {"id": pre_checkout_query_id, "ok": ok, "error": error_message}))
        return True

    async def inquire_transaction(self, transaction_id: str):
        result = self.inquire_result if hasattr(self, "inquire_result") else {}
        self.calls.append(("inquire_transaction", {"id": transaction_id}))
        return result


@pytest.fixture
def fake_api() -> FakeAPI:
    return FakeAPI()


class MemberAPI(FakeAPI):
    def __init__(self) -> None:
        super().__init__()
        self.members: dict[str, str] = {}
        self.member_errors: dict[str, Exception] = {}

    async def call(self, method: str, payload: dict | None = None):
        if method == "getChatMember":
            data = dict(payload or {})
            self.calls.append((method, data))
            ref = str(data.get("chat_id") or "")
            if ref in self.member_errors:
                raise self.member_errors[ref]
            status = self.members.get(ref, "member")
            return {"status": status, "user": {"id": data.get("user_id")}}
        return await super().call(method, payload)


class FakeDelivery:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.photos: list[dict] = []
        self.documents: list[dict] = []

    async def send_text(self, chat_id: int, text: str, keyboard=None) -> None:
        self.sent.append({"chat_id": chat_id, "text": text, "keyboard": keyboard})

    async def send_photo(self, chat_id: int, photo, caption: str = "", keyboard=None) -> None:
        self.photos.append({"chat_id": chat_id, "photo": photo, "caption": caption, "keyboard": keyboard})

    async def send_document(self, chat_id: int, document, caption: str = "", keyboard=None) -> None:
        self.documents.append({"chat_id": chat_id, "document": document, "caption": caption, "keyboard": keyboard})

    def last(self, chat_id: int | None = None) -> dict:
        items = [item for item in self.sent if chat_id is None or item["chat_id"] == chat_id]
        assert items, "no messages were sent"
        return items[-1]

    def texts(self, chat_id: int | None = None) -> list[str]:
        return [item["text"] for item in self.sent if chat_id is None or item["chat_id"] == chat_id]


class FakeManager:
    def __init__(self) -> None:
        self.notified = 0
        self.cancelled: list[tuple[str, int]] = []
        self.cancel_result = "درخواست لغو ثبت شد."

    def notify(self) -> None:
        self.notified += 1

    async def cancel_job(self, job_id: str, user_id: int) -> str:
        self.cancelled.append((job_id, user_id))
        return self.cancel_result


class FakeBackups:
    def __init__(self) -> None:
        self.configured = False
        self.restore_requested = False
        self.last_success_at: str | None = None
        self.last_error = ""
        self.calls = 0
        self.ok = True
        self.backup_info = {"name": "snap.snap.enc", "size": 2048}
        self.snapshots: list[dict] = []
        self.backup_error: Exception | None = None
        self.restore_error: Exception | None = None

    async def critical_checkpoint(self, *, timeout: float = 8.0) -> bool:
        self.calls += 1
        return self.ok

    async def history(self, limit: int = 5) -> list[dict]:
        return []

    async def list_snapshots(self, limit: int = 8) -> list[dict]:
        return list(self.snapshots)[:limit]

    async def backup_now(self, *, reason: str = "manual") -> dict:
        if self.backup_error is not None:
            raise self.backup_error
        return dict(self.backup_info)

    async def restore_snapshot(self, name: str) -> dict:
        if self.restore_error is not None:
            raise self.restore_error
        return {"new_name": f"{name}-restored", "name": name}


class FakePayments:
    def __init__(self) -> None:
        self.precheckouts: list[dict] = []
        self.payments: list[tuple[dict, int]] = []
        self.invoices: list[tuple[int, str]] = []
        self.invoice_ok = True
        self.reconcile_result = "استعلام انجام شد."
        self.manual_result = "فعال شد."
        self.reconcile_calls: list[tuple[str, int]] = []
        self.manual_calls: list[tuple[str, int]] = []

    async def handle_pre_checkout(self, query: dict) -> None:
        self.precheckouts.append(query)

    async def handle_successful_payment(self, message: dict, user_id: int) -> None:
        self.payments.append((message, user_id))

    async def send_invoice_for_order(self, chat_id: int, order: dict) -> bool:
        self.invoices.append((chat_id, str(order["id"])))
        return self.invoice_ok

    async def reconcile_order(self, order_id: str, actor_id: int) -> str:
        self.reconcile_calls.append((order_id, actor_id))
        return self.reconcile_result

    async def manual_activate(self, order_id: str, actor_id: int) -> str:
        self.manual_calls.append((order_id, actor_id))
        return self.manual_result


class FakeAds:
    def __init__(self) -> None:
        self.sent: list[tuple[int, int]] = []

    async def maybe_send(self, user_id: int, chat_id: int) -> bool:
        self.sent.append((user_id, chat_id))
        return True

    async def stats(self) -> dict:
        return {"total": 0, "active": 0, "impressions": 0}


class FakeBroadcasts:
    def __init__(self) -> None:
        self.started = False
        self.created: list[dict] = []
        self.statuses: list[tuple[int, str]] = []
        self.counts_result = {"sent": 0, "pending": 0, "failed": 0, "skipped": 0}

    async def start(self) -> None:
        self.started = True

    async def stop(self, grace: float = 5.0) -> None:
        self.started = False

    async def create(self, actor_id: int, **kwargs) -> tuple[int, int]:
        self.created.append(kwargs)
        return len(self.created), 3

    async def set_status(self, broadcast_id: int, action: str) -> str:
        self.statuses.append((broadcast_id, action))
        return f"وضعیت ارسال #{broadcast_id}: {action}"

    async def counts(self, broadcast_id: int) -> dict:
        return dict(self.counts_result)


class BotHarness:
    def __init__(self, bot, *, api, delivery, manager, backups, payments, ads, broadcasts, quota) -> None:
        self.bot = bot
        self.api = api
        self.delivery = delivery
        self.manager = manager
        self.backups = backups
        self.payments = payments
        self.ads = ads
        self.broadcasts = broadcasts
        self.quota = quota

    async def drain(self) -> None:
        if self.bot._bg_tasks:
            await asyncio.gather(*list(self.bot._bg_tasks), return_exceptions=True)
        if self.bot.admin._tasks:
            await asyncio.gather(*list(self.bot.admin._tasks), return_exceptions=True)

    def answers(self) -> list[dict]:
        return [payload for name, payload in self.api.calls if name == "answer_callback_query"]


@pytest.fixture
def make_bot(db: Database, make_config, fernet_key: str):
    from bale_bot.bot import Bot
    from bale_bot.quota import QuotaService

    def factory(**config_overrides: object) -> BotHarness:
        config = make_config(**config_overrides)
        api = MemberAPI()
        delivery = FakeDelivery()
        manager = FakeManager()
        backups = FakeBackups()
        payments = FakePayments()
        ads = FakeAds()
        broadcasts = FakeBroadcasts()
        quota = QuotaService(db)
        bot = Bot(
            config, db, api, quota, manager, delivery, backups, payments, ads, broadcasts,  # type: ignore[arg-type]
        )
        return BotHarness(
            bot,
            api=api,
            delivery=delivery,
            manager=manager,
            backups=backups,
            payments=payments,
            ads=ads,
            broadcasts=broadcasts,
            quota=quota,
        )

    return factory
