from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from bale_bot.config import Config, ConfigError, parse_user_ids, validate_fernet_key
from bale_bot.quota import QuotaError, QuotaService, tehran_day_start
from bale_bot.snapshot import SnapshotError, decrypt_snapshot, encrypt_database_file, verify_sqlite_bytes
from bale_bot.storage import DEFAULT_MAX_DOWNLOAD_BYTES, Database
from bale_bot.util import (
    esc,
    format_bytes,
    format_duration,
    normalize_code,
    normalize_digits,
    parse_positive_int,
    safe_url,
    tehran_day,
)


def _valid_env(key: str) -> dict[str, str]:
    return {
        "BALE_BOT_TOKEN": "123456:ABCdef",
        "OWNER_IDS": "111, 222",
        "STATE_ENCRYPTION_KEY": key,
    }


def test_config_from_env_parses_values(fernet_key: str, tmp_path: Path) -> None:
    env = _valid_env(fernet_key)
    env.update(
        {
            "STATE_DB": str(tmp_path / "x.db"),
            "STATE_BACKUP_REPOSITORY": "owner/bot",
            "STATE_BACKUP_TOKEN": "tok",
            "STATE_BACKUP_REQUIRED": "true",
            "STATE_BOOTSTRAP": "fresh",
            "SEGMENT_SECONDS": "120",
            "GOOGLE_API_KEY": "k",
            "GOOGLE_CSE_ID": "c",
            "RESTORE_FLAG_FILE": "checkpoint/custom.flag",
        }
    )
    config = Config.from_env(env)
    assert config.bot_token == "123456:ABCdef"
    assert config.owners == frozenset({111, 222})
    assert config.backups_configured is True
    assert config.bootstrap is True
    assert config.segment_seconds == 120
    assert config.restore_flag_path == Path("checkpoint/custom.flag")
    assert config.payments_configured is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda env: env.pop("BALE_BOT_TOKEN"),
        lambda env: env.update(BALE_BOT_TOKEN="bad token"),
        lambda env: env.update(STATE_ENCRYPTION_KEY="not-a-key"),
        lambda env: env.update(OWNER_IDS="abc"),
        lambda env: env.update(OWNER_IDS="-5"),
        lambda env: env.update(STATE_BACKUP_REQUIRED="true"),
        lambda env: env.update(GOOGLE_API_KEY="only-key"),
        lambda env: env.update(SEGMENT_SECONDS="5"),
        lambda env: env.update(STATE_BACKUP_BRANCH="../evil"),
    ],
)
def test_config_rejects_invalid_env(fernet_key: str, mutate) -> None:
    env = _valid_env(fernet_key)
    mutate(env)
    with pytest.raises(ConfigError):
        Config.from_env(env)


def test_parse_user_ids_and_key_validation(fernet_key: str) -> None:
    assert parse_user_ids("1,2, 3") == frozenset({1, 2, 3})
    assert parse_user_ids("") == frozenset()
    assert validate_fernet_key(fernet_key) == fernet_key
    with pytest.raises(ConfigError):
        parse_user_ids("1,x")
    with pytest.raises(ConfigError):
        validate_fernet_key("bad")


def test_util_helpers() -> None:
    assert normalize_digits("۱۲۳۴۵۶۷۸۹۰") == "1234567890"
    assert normalize_digits("٠١٢٣") == "0123"
    assert parse_positive_int(" ۴۲ ") == 42
    assert parse_positive_int("+42") is None
    assert parse_positive_int("0") is None
    assert parse_positive_int("x") is None
    assert esc("<b>a   b</b>", 100) == "&lt;b&gt;a b&lt;/b&gt;"
    assert esc("abcdef", 3) == "ab…"
    assert normalize_code(" ab-12_ ") == "AB-12_"
    assert normalize_code("a") == ""
    assert normalize_code("سلام") == ""
    assert safe_url("https://example.com/a") == "https://example.com/a"
    assert safe_url("javascript:alert(1)") is None
    assert safe_url("file:///etc/passwd") is None
    assert "MB" in format_bytes(5 * 1024 * 1024) or "مگابایت" in format_bytes(5 * 1024 * 1024)
    assert format_bytes(0)
    assert format_duration(90)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert tehran_day(now) == "2026-01-01"
    assert tehran_day_start(now).startswith("2025-12-31T20:30:00")


def _build_sqlite(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE users(id INTEGER PRIMARY KEY, x TEXT);
            CREATE TABLE jobs(id TEXT PRIMARY KEY);
            CREATE TABLE orders(id TEXT PRIMARY KEY);
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta(key, value) VALUES('revision', '7');
            INSERT INTO users(id, x) VALUES(1, 'a');
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_snapshot_roundtrip_and_tamper_detection(tmp_path: Path, fernet_key: str) -> None:
    source = tmp_path / "live.db"
    _build_sqlite(source)
    data, envelope = encrypt_database_file(source, fernet_key, max_bytes=1024 * 1024)
    assert envelope["version"] == 1
    assert envelope["sha256"]
    assert b"users" not in data
    parsed, plain = decrypt_snapshot(data, [fernet_key], max_bytes=1024 * 1024)
    assert parsed["sha256"] == envelope["sha256"]
    verify_sqlite_bytes(plain)

    other_key = Fernet.generate_key().decode("ascii")
    with pytest.raises(SnapshotError):
        decrypt_snapshot(data, [other_key], max_bytes=1024 * 1024)
    assert decrypt_snapshot(data, [other_key, fernet_key], max_bytes=1024 * 1024)[1] == plain

    tampered = bytearray(data)
    tampered[-5] ^= 0x01
    with pytest.raises(SnapshotError):
        decrypt_snapshot(bytes(tampered), [fernet_key], max_bytes=1024 * 1024)

    with pytest.raises(SnapshotError):
        encrypt_database_file(source, fernet_key, max_bytes=10)


def test_verify_sqlite_rejects_missing_tables(tmp_path: Path) -> None:
    path = tmp_path / "other.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    with pytest.raises(SnapshotError):
        verify_sqlite_bytes(path.read_bytes())
    with pytest.raises(SnapshotError):
        verify_sqlite_bytes(b"not a database")


async def test_migration_raises_legacy_download_limit(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    first = Database(path)
    await first.connect()
    assert await first.get_int("max_download_bytes") == DEFAULT_MAX_DOWNLOAD_BYTES
    await first.set_setting("max_download_bytes", 150_000_000)
    await first.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    await first.close()

    second = Database(path)
    await second.connect()
    assert await second.get_int("max_download_bytes") == DEFAULT_MAX_DOWNLOAD_BYTES
    await second.set_setting("max_download_bytes", 123_456_789)
    await second.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    await second.close()

    third = Database(path)
    await third.connect()
    assert await third.get_int("max_download_bytes") == 123_456_789
    await third.close()


async def test_storage_migrations_settings_and_choices(db: Database) -> None:
    rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    names = {row["name"] for row in rows}
    for required in ("meta", "users", "jobs", "orders", "settings", "admin_members", "updates", "choices", "sessions"):
        assert required in names
    assert await db.get_int("free_search_limit") == 5
    assert await db.get_bool("free_download_enabled") is False
    await db.set_setting("free_search_limit", 9)
    assert await db.get_int("free_search_limit") == 9
    assert (await db.all_settings())["free_search_limit"] == 9

    await db.sync_owners(frozenset({1, 2}))
    rows = await db.fetchall("SELECT user_id, role FROM admin_members ORDER BY user_id")
    assert [(r["user_id"], r["role"]) for r in rows] == [(1, "owner"), (2, "owner")]
    await db.sync_owners(frozenset({2}))
    rows = await db.fetchall("SELECT user_id FROM admin_members")
    assert [r["user_id"] for r in rows] == [2]

    token = await db.add_choice(10, 20, "yt_video", {"url": "https://x"})
    assert await db.get_choice(token, user_id=11, chat_id=20) is None
    choice = await db.get_choice(token, user_id=10, chat_id=20, kind="yt_video")
    assert choice and choice["payload"]["url"] == "https://x"
    assert await db.get_choice(token, user_id=10, chat_id=20, kind="other") is None
    await db.drop_choice(token)
    assert await db.get_choice(token, user_id=10, chat_id=20) is None

    await db.set_session(10, 20, "yt_search", {"x": 1})
    assert await db.get_session(10, 20) == {"action": "yt_search", "payload": {"x": 1}}
    await db.clear_session(10, 20)
    assert await db.get_session(10, 20) is None

    await db.store_updates([{"update_id": 5, "message": {}}, {"update_id": 6, "message": {}}])
    assert await db.meta_get("offset") == "7"
    pending = await db.pending_updates(10)
    assert [uid for uid, _ in pending] == [5, 6]
    await db.mark_processed(5)
    assert [uid for uid, _ in await db.pending_updates(10)] == [6]
    await db.store_updates([{"update_id": 5, "message": {}}, {"update_id": 7, "message": {}}])
    assert [uid for uid, _ in await db.pending_updates(10)] == [6, 7]
    assert await db.meta_get("offset") == "8"

    await db.audit(1, "test.action", "target", extra=5)
    audit_row = await db.fetchone("SELECT * FROM audit WHERE action='test.action'")
    assert audit_row and audit_row["actor_id"] == 1 and '"extra": 5' in audit_row["details"]
    await db.health("demo", False, "boom")
    await db.health("demo", True, "ok")
    health_row = await db.fetchone("SELECT * FROM provider_health WHERE provider='demo'")
    assert health_row and health_row["status"] == "ok" and health_row["last_error_at"]


async def test_storage_tx_rolls_back(db: Database) -> None:
    with pytest.raises(RuntimeError):
        async with db.tx() as conn:
            await conn.execute("INSERT INTO meta(key, value) VALUES('rollback_marker', '1')")
            raise RuntimeError("abort")
    assert await db.meta_get("rollback_marker") is None


async def test_quota_free_search_limit_and_refund(db: Database) -> None:
    quota = QuotaService(db)
    await db.set_setting("free_search_limit", 2)
    await db.set_setting("active_jobs_per_user", 10)
    ids = []
    for i in range(2):
        job_id, created = await quota.admit_job(
            user_id=100, chat_id=100, kind="youtube_search", args={"query": "x"}, lane="metadata", source_update_id=1000 + i
        )
        assert created is True
        ids.append(job_id)
    # duplicate source update returns the same job without consuming quota
    same_id, created = await quota.admit_job(
        user_id=100, chat_id=100, kind="youtube_search", args={"query": "x"}, lane="metadata", source_update_id=1000
    )
    assert same_id == ids[0] and created is False
    with pytest.raises(QuotaError) as exc:
        await quota.admit_job(user_id=100, chat_id=100, kind="web_search", args={}, lane="metadata")
    assert exc.value.code == "search_limit"
    status = await quota.status(100)
    assert status["search_used"] == 2 and status["search_left"] == 0 and status["premium"] is False
    assert status["download_allowed"] is False

    # refund cancels one search reservation, so another search is admitted
    await quota.refund_search(user_id=100, job_id=ids[-1])
    assert (await quota.status(100))["search_used"] == 1
    await quota.refund_search(user_id=100, job_id=ids[-1])
    assert (await quota.status(100))["search_used"] == 1
    await quota.admit_job(user_id=100, chat_id=100, kind="web_search", args={}, lane="metadata")


async def test_quota_limits_active_queue_and_maintenance(db: Database) -> None:
    quota = QuotaService(db)
    await db.set_setting("active_jobs_per_user", 1)
    await quota.admit_job(user_id=5, chat_id=5, kind="web_search", args={}, lane="metadata")
    with pytest.raises(QuotaError) as exc:
        await quota.admit_job(user_id=5, chat_id=5, kind="web_search", args={}, lane="metadata")
    assert exc.value.code == "active_limit"

    await db.set_setting("queue_max", 1)
    with pytest.raises(QuotaError) as exc2:
        await quota.admit_job(user_id=6, chat_id=6, kind="web_search", args={}, lane="metadata")
    assert exc2.value.code == "queue_full"

    await db.set_setting("maintenance", True)
    with pytest.raises(QuotaError) as exc3:
        await quota.admit_job(user_id=6, chat_id=6, kind="web_search", args={}, lane="metadata")
    assert exc3.value.code == "maintenance"
    await db.set_setting("queue_max", 10)
    await db.set_setting("active_jobs_per_user", 10)
    await db.execute("INSERT INTO admin_members(user_id, role, granted_by, created_at) VALUES(99, 'owner', 99, 'x')")
    await quota.admit_job(user_id=99, chat_id=99, kind="web_search", args={}, lane="metadata")


async def test_quota_premium_download_charge_and_release(db: Database, tmp_path: Path, make_config) -> None:
    quota = QuotaService(db)
    with pytest.raises(QuotaError) as exc:
        await quota.admit_job(user_id=7, chat_id=7, kind="youtube_download", args={}, lane="download")
    assert exc.value.code == "premium_required"

    ends = await quota.grant_premium(7, days=30, source="admin", reference="ref-1", traffic_mb=10)
    assert ends
    assert await quota.premium_active(7) is True
    status = await quota.status(7)
    assert status["premium"] is True and status["search_left"] is None and status["premium_daily_mb"] == 10

    job_id, _ = await quota.admit_job(user_id=7, chat_id=7, kind="youtube_download", args={}, lane="download")
    mb = 1024 * 1024
    remaining = await quota.charge_download(user_id=7, job_id=job_id, size=4 * mb)
    assert remaining == 6 * mb
    # idempotent charge returns remaining without double charging
    assert await quota.charge_download(user_id=7, job_id=job_id, size=4 * mb) == 6 * mb
    assert (await quota.status(7))["premium_daily_used"] == 4 * mb

    await quota.release_download(user_id=7, job_id=job_id)
    assert (await quota.status(7))["premium_daily_used"] == 0
    assert (await db.fetchone("SELECT quota_state FROM jobs WHERE id=?", (job_id,)))["quota_state"] == "released"

    # over-quota download is rejected
    job2, _ = await quota.admit_job(user_id=7, chat_id=7, kind="url_file", args={}, lane="download")
    with pytest.raises(QuotaError) as exc2:
        await quota.charge_download(user_id=7, job_id=job2, size=11 * mb)
    assert exc2.value.code == "traffic_limit"

    await quota.reset_quota(7)
    status_after = await quota.status(7)
    assert status_after["premium_daily_used"] == 0
    await quota.revoke_premium(7)
    assert await quota.premium_active(7) is False


async def test_quota_free_download_uses_free_balance(db: Database) -> None:
    quota = QuotaService(db)
    await db.set_setting("free_download_enabled", True)
    await db.set_setting("free_traffic_mb", 2)
    await db.ensure_user(8)
    mb = 1024 * 1024
    job_id, _ = await quota.admit_job(user_id=8, chat_id=8, kind="url_file", args={}, lane="download")
    assert await quota.charge_download(user_id=8, job_id=job_id, size=mb) == mb
    assert (await quota.status(8))["traffic_bytes"] == mb
    await quota.release_download(user_id=8, job_id=job_id)
    assert (await quota.status(8))["traffic_bytes"] == 2 * mb


async def test_orders_coupons_and_payment_activation(db: Database) -> None:
    quota = QuotaService(db)
    plan = await db.fetchone("SELECT * FROM plans WHERE active=1 ORDER BY id LIMIT 1")
    assert plan is not None
    full_price = int(plan["price_irr"])
    discounted = max(1, round(full_price * 80 / 100))
    await quota.create_coupon("OFF20", 20, max_uses=1, expires_at=None)
    order = await quota.create_order(50, plan["id"], coupon_code="OFF20")
    assert order["amount_irr"] == discounted and order["discount_percent"] == 20
    assert order["payload"].startswith("ord:")

    updated = await quota.apply_coupon_to_order(order["id"], 50, None)
    assert updated and updated["amount_irr"] == full_price and updated["coupon_code"] is None
    updated = await quota.apply_coupon_to_order(order["id"], 50, "OFF20")
    assert updated and updated["amount_irr"] == discounted
    with pytest.raises(QuotaError):
        await quota.apply_coupon_to_order(order["id"], 50, "NOPE")

    marked = await quota.mark_precheckout(order["payload"], "pc-1")
    assert marked and marked["precheckout_tx_id"] == "pc-1"

    payment = {
        "invoice_payload": order["payload"],
        "telegram_payment_charge_id": "charge-1",
        "provider_payment_charge_id": "prov-1",
        "total_amount": discounted,
        "currency": "IRR",
    }
    wrong_amount = dict(payment, total_amount=1)
    assert await quota.activate_payment(wrong_amount) == (False, await quota.get_order(order["id"]))
    wrong_currency = dict(payment, currency="USD")
    assert (await quota.activate_payment(wrong_currency))[0] is False

    activated, result = await quota.activate_payment(payment)
    assert activated is True and result is not None
    assert result["ends_at"] and result["order"]["status"] == "paid"
    paid_order = await quota.get_order(order["id"])
    assert paid_order["status"] == "paid" and paid_order["telegram_charge_id"] == "charge-1"
    assert await quota.premium_active(50) is True
    coupon_row = await db.fetchone("SELECT used FROM coupons WHERE code='OFF20'")
    assert coupon_row["used"] == 1

    # same charge replay → activated True but replay shape (no ends_at) → silent
    replay = await quota.activate_payment(payment)
    assert replay[0] is True and "ends_at" not in (replay[1] or {})
    assert await quota.premium_active(50) is True
    # different charge on already-paid order → rejected, order returned as paid for owner alert
    dup = await quota.activate_payment(dict(payment, telegram_payment_charge_id="charge-2"))
    assert dup[0] is False and dup[1]["status"] == "paid"
    # unknown payload
    assert await quota.activate_payment(dict(payment, invoice_payload="unknown")) == (False, None)

    # premium extension stacks on remaining time
    await quota.grant_premium(50, days=10, source="admin", reference="ref-x")
    user = await db.get_user(50)
    assert user is not None and user["premium_until"] > paid_order["paid_at"]


async def test_tehran_day_start_is_iso() -> None:
    now = datetime(2026, 3, 21, 0, 0, tzinfo=UTC)
    start = datetime.fromisoformat(tehran_day_start(now))
    assert start == datetime(2026, 3, 20, 20, 30, tzinfo=UTC)
    assert start.astimezone(timezone(timedelta(hours=3, minutes=30))).hour == 0


async def test_pinned_resolver_builds_aiohttp_resolve_results() -> None:
    import socket

    from bale_bot.http import PinnedResolver

    resolver = PinnedResolver()
    resolver.pinned["example.com"] = ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]
    results = await resolver.resolve("example.com", 443, family=socket.AF_UNSPEC)
    assert [item["host"] for item in results] == ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]
    assert results[0] == {
        "hostname": "example.com",
        "host": "93.184.216.34",
        "port": 443,
        "family": socket.AF_INET,
        "proto": socket.IPPROTO_TCP,
        "flags": socket.AI_NUMERICHOST,
    }
    assert results[1]["family"] == socket.AF_INET6
    v6_only = await resolver.resolve("example.com", 443, family=socket.AF_INET6)
    assert [item["host"] for item in v6_only] == ["2606:2800:220:1:248:1893:25c8:1946"]
    resolver.pinned["v4.example.com"] = ["93.184.216.34"]
    with pytest.raises(OSError):
        await resolver.resolve("v4.example.com", 443, family=socket.AF_INET6)
