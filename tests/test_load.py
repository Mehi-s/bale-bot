from __future__ import annotations

import asyncio
import time

from bale_bot.bot import BTN_WEB_SEARCH

MB = 1024 * 1024
SEED_USERS = 10_000
BURSTS = (20, 35, 50)


def _msg(update_id: int, text: str, user_id: int) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id, "first_name": "کاربر", "username": f"u{user_id}"},
            "chat": {"id": user_id, "type": "private"},
            "text": text,
        },
    }


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return ordered[index]


async def test_load_10k_users_menu_and_admission_bursts(db, make_bot):
    now = "2026-12-26T00:00:00Z"
    async with db.tx() as conn:
        await conn.executemany(
            "INSERT INTO users(id, username, first_name, traffic_bytes, premium_daily_mb, created_at, last_seen_at) "
            "VALUES(?, ?, ?, ?, 2000, ?, ?)",
            [(200_000 + i, f"u{200_000 + i}", f"User {i}", 60 * MB, now, now) for i in range(SEED_USERS)],
        )
    total_users = (await db.fetchone("SELECT COUNT(*) AS n FROM users"))["n"]
    assert total_users == SEED_USERS
    await db.set_setting("queue_max", 600)

    harness = make_bot()
    menu_latencies: list[float] = []
    admission_latencies: list[float] = []
    next_update_id = 1
    next_user = 200_000
    try:
        for burst in BURSTS:
            async def menu_call(user_id: int, update_id: int) -> None:
                started = time.perf_counter()
                await harness.bot.handle_update(_msg(update_id, "/start", user_id))
                menu_latencies.append(time.perf_counter() - started)

            users = list(range(next_user, next_user + burst))
            next_user += burst
            started = time.perf_counter()
            await asyncio.gather(
                *(menu_call(uid, next_update_id + offset) for offset, uid in enumerate(users))
            )
            burst_seconds = time.perf_counter() - started
            assert burst_seconds < burst * 1.0, f"menu burst of {burst} took {burst_seconds:.2f}s"
            next_update_id += burst
            await harness.drain()

            async def admit_call(user_id: int) -> None:
                started = time.perf_counter()
                job_id, created = await harness.quota.admit_job(
                    user_id=user_id,
                    chat_id=user_id,
                    kind="web_search",
                    args={"query": "load"},
                    lane="metadata",
                )
                admission_latencies.append(time.perf_counter() - started)
                assert created and job_id

            users = list(range(next_user, next_user + burst))
            next_user += burst
            started = time.perf_counter()
            await asyncio.gather(*(admit_call(uid) for uid in users))
            burst_seconds = time.perf_counter() - started
            assert burst_seconds < burst * 1.0, f"admission burst of {burst} took {burst_seconds:.2f}s"
    finally:
        await harness.drain()

    menu_p95 = _p95(menu_latencies)
    admission_p95 = _p95(admission_latencies)
    menu_throughput = len(menu_latencies) / sum(menu_latencies)
    admission_throughput = len(admission_latencies) / sum(admission_latencies)
    print(
        f"\nload-test: users={SEED_USERS} menu_p95={menu_p95 * 1000:.1f}ms "
        f"admission_p95={admission_p95 * 1000:.1f}ms "
        f"menu_throughput={menu_throughput:.0f}/s admission_throughput={admission_throughput:.0f}/s"
    )

    assert menu_p95 < 1.0, f"menu p95 {menu_p95:.3f}s exceeds 1s"
    assert admission_p95 < 1.0, f"admission p95 {admission_p95:.3f}s exceeds 1s"
    last = harness.delivery.last(200_000)
    labels = [button["text"] for row in last["keyboard"]["keyboard"] for button in row]
    assert BTN_WEB_SEARCH in labels

    queued = (await db.fetchone("SELECT COUNT(*) AS n FROM jobs WHERE status='queued'"))["n"]
    assert queued == sum(BURSTS)
    admitted_users = (
        await db.fetchone("SELECT COUNT(*) AS n FROM users WHERE id>=? AND search_used=1", (200_000,))
    )["n"]
    assert admitted_users == sum(BURSTS)
