from __future__ import annotations

import json
from typing import Any

from bale_bot.api import BaleError
from bale_bot.bot import (
    BTN_ACCOUNT,
    BTN_ADMIN,
    BTN_BUY,
    BTN_GITHUB,
    BTN_READ_PAGE,
    BTN_SUPPORT,
    BTN_TG_POSTS,
    BTN_URL_FILE,
    BTN_WEB_SEARCH,
    BTN_YT_CHANNEL,
    BTN_YT_SEARCH,
)
from bale_bot.storage import Database
from bale_bot.util import iso


def msg(
    update_id: int,
    text: str | None = "",
    *,
    user_id: int = 500,
    chat_id: int | None = None,
    chat_type: str = "private",
    first_name: str = "علی",
    username: str = "ali",
    **extra: Any,
) -> dict[str, Any]:
    chat_id = user_id if chat_id is None else chat_id
    message: dict[str, Any] = {
        "message_id": update_id,
        "from": {"id": user_id, "first_name": first_name, "username": username},
        "chat": {"id": chat_id, "type": chat_type},
        **extra,
    }
    if text is not None:
        message["text"] = text
    return {"update_id": update_id, "message": message}


def cb(update_id: int, data: str, *, user_id: int = 500, chat_id: int | None = None, message_id: int = 77) -> dict[str, Any]:
    chat_id = user_id if chat_id is None else chat_id
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": user_id, "first_name": "علی", "username": "ali"},
            "message": {"message_id": message_id, "chat": {"id": chat_id, "type": "private"}},
            "data": data,
        },
    }


async def _jobs(db: Database) -> list[dict[str, Any]]:
    return await db.fetchall("SELECT * FROM jobs ORDER BY rowid")


def _buttons(keyboard: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not keyboard:
        return []
    rows = keyboard.get("inline_keyboard") or keyboard.get("keyboard") or []
    return [button for row in rows for button in row if button]


async def test_start_menu_keyboard_owner_flag_and_ads(
    db: Database, make_bot
) -> None:
    h = make_bot()
    await h.bot.handle_update(msg(1, "/start"))
    text = h.delivery.last(500)["text"]
    assert "سلام علی" in text
    labels = [b["text"] for b in _buttons(h.delivery.last(500)["keyboard"])]
    assert BTN_WEB_SEARCH in labels and BTN_ADMIN not in labels
    await h.drain()
    assert h.ads.sent == [(500, 500)]

    await h.bot.handle_update(msg(2, "/start", user_id=900001, first_name="مالک", username="owner"))
    owner_labels = [b["text"] for b in _buttons(h.delivery.last(900001)["keyboard"])]
    assert BTN_ADMIN in owner_labels
    await h.drain()
    assert h.ads.sent == [(500, 500)]


async def test_commands_cover_menu_help_status_buy_cancel_unknown(make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(msg(1, "/menu"))
    assert "منوی اصلی" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(2, "/help"))
    assert "راهنمای ربات" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(3, "/status"))
    status = h.delivery.last(500)["text"]
    assert "حساب من" in status and "حساب رایگان" in status
    await h.bot.handle_update(msg(4, "/buy"))
    plans = h.delivery.last(500)["text"]
    assert "اشتراک پریمیوم" in plans
    assert any(b.get("callback_data", "").startswith("plan:") for b in _buttons(h.delivery.last(500)["keyboard"]))
    await h.bot.handle_update(msg(5, "/cancel"))
    assert "لغو شد" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(6, "/bogus"))
    assert "دستور شناخته نشد" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(7, "/start@some_other_bot"))
    assert "به ربات جستجو" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(8, "/start"))
    assert "سلام علی" in h.delivery.last(500)["text"]


async def test_group_chat_plain_text_and_media_hints(make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(msg(1, "/start", chat_type="group", chat_id=-100))
    assert "گفتگوی خصوصی" in h.delivery.last(-100)["text"]
    count = len(h.delivery.sent)
    await h.bot.handle_update(msg(2, "سلام گروه", chat_type="group", chat_id=-100))
    assert len(h.delivery.sent) == count
    await h.bot.handle_update(msg(3, "سلام"))
    assert "از دکمه‌های منوی زیر" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(4, "", photo=[{"file_id": "p1"}]))
    assert "برای استفاده از قابلیت‌ها" in h.delivery.last(500)["text"]


async def test_banned_user_blocked_everywhere(db: Database, make_bot) -> None:
    h = make_bot()
    await db.ensure_user(500, "ali", "علی")
    await db.execute("UPDATE users SET banned_at=? WHERE id=?", (iso(), 500))
    await h.bot.handle_update(msg(1, "/start"))
    assert "مسدود" in h.delivery.last(500)["text"]
    await h.bot.handle_update(cb(2, "menu:buy"))
    answer = h.answers()[-1]
    assert answer["show_alert"] is True and "مسدود" in str(answer["text"])
    assert "اشتراک پریمیوم" not in " ".join(h.delivery.texts(500))
    await h.drain()
    assert h.ads.sent == []


async def test_payment_updates_are_routed_to_payment_service(make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update({"update_id": 1, "pre_checkout_query": {"id": "q-1"}})
    assert h.payments.precheckouts == [{"id": "q-1"}]
    payment_update = msg(2, None, successful_payment={"telegram_payment_charge_id": "chg-1"})
    await h.bot.handle_update(payment_update)
    assert h.payments.payments == [(payment_update["message"], 500)]
    assert h.delivery.sent == []


async def test_membership_gate_join_flow_cache_and_fail_open(db: Database, make_bot) -> None:
    h = make_bot()
    await db.execute(
        "INSERT INTO channels(kind, title, ref, url, enabled, position) VALUES('mandatory', 'کانال تست', '@chan', 'https://ble.ir/chan', 1, 0)"
    )
    h.api.members["@chan"] = "left"
    await h.bot.handle_update(msg(1, "/start"))
    gate = h.delivery.last(500)
    assert "عضویت اجباری" in gate["text"]
    gate_buttons = _buttons(gate["keyboard"])
    assert any(b.get("callback_data") == "check:join" for b in gate_buttons)
    assert any(b.get("url") == "https://ble.ir/chan" for b in gate_buttons)
    assert "به ربات جستجو" not in " ".join(h.delivery.texts(500))
    assert any(name == "getChatMember" for name, _ in h.api.calls)

    h.api.members["@chan"] = "member"
    checks_before = sum(1 for name, _ in h.api.calls if name == "getChatMember")
    await h.bot.handle_update(cb(2, "check:join"))
    assert h.answers()[-1]["text"] == "عضویت شما تأیید شد ✅"
    assert "عضویت تأیید شد!" in h.delivery.last(500)["text"]
    checks_after = sum(1 for name, _ in h.api.calls if name == "getChatMember")
    assert checks_after == checks_before + 1
    await h.bot.handle_update(msg(3, "/help"))
    assert sum(1 for name, _ in h.api.calls if name == "getChatMember") == checks_after
    assert "راهنمای ربات" in h.delivery.last(500)["text"]

    h.api.member_errors["@chan"] = BaleError(400, "chat not found")
    h.bot.invalidate_join_cache()
    await h.bot.handle_update(msg(4, "/help"))
    assert "راهنمای ربات" in h.delivery.last(500)["text"]
    health = await db.fetchone("SELECT * FROM provider_health WHERE provider='membership_gate'")
    assert health is not None and health["status"] == "error"


async def test_web_search_session_enqueue_dedupe_and_cancel(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(msg(1, BTN_WEB_SEARCH))
    assert "جستجوی وب" in h.delivery.last(500)["text"]
    session = await db.get_session(500, 500)
    assert session is not None and session["action"] == "web_search"

    await h.bot.handle_update(msg(2, "اخبار فناوری"))
    assert await db.get_session(500, 500) is None
    jobs = await _jobs(db)
    assert len(jobs) == 1
    assert jobs[0]["kind"] == "web_search" and jobs[0]["lane"] == "metadata"
    assert json.loads(jobs[0]["args"]) == {"query": "اخبار فناوری"}
    assert h.manager.notified == 1
    ack = h.delivery.last(500)
    assert "صف پردازش" in ack["text"]
    assert _buttons(ack["keyboard"])[0]["callback_data"] == f"job:cancel:{jobs[0]['id']}"
    await h.drain()
    assert (500, 500) in h.ads.sent

    # the same update id replayed (e.g. after a crash) must not create a second job
    await db.set_session(500, 500, "web_search", {}, ttl=900)
    await h.bot.handle_update(msg(2, "اخبار فناوری"))
    assert len(await _jobs(db)) == 1
    assert h.manager.notified == 1

    await h.bot.handle_update(msg(3, BTN_YT_SEARCH))
    assert (await db.get_session(500, 500))["action"] == "yt_search"
    await h.bot.handle_update(msg(4, "/cancel"))
    assert await db.get_session(500, 500) is None
    assert "لغو شد" in h.delivery.last(500)["text"]

    await h.bot.handle_update(msg(5, BTN_YT_SEARCH))
    await h.bot.handle_update(msg(6, "/help"))
    assert await db.get_session(500, 500) is None
    assert "راهنمای ربات" in h.delivery.last(500)["text"]


async def test_session_prompt_rejects_non_text_and_preserves_session(db: Database, make_bot) -> None:
    h = make_bot()
    await h.quota.grant_premium(500, days=30, source="test", reference="ref-tg")
    await h.bot.handle_update(msg(1, BTN_TG_POSTS))
    assert (await db.get_session(500, 500))["action"] == "tg_channel"
    await h.bot.handle_update(msg(2, "", photo=[{"file_id": "p"}]))
    assert "لطفاً یک پیام متنی بفرستید" in h.delivery.last(500)["text"]
    assert (await db.get_session(500, 500))["action"] == "tg_channel"
    await h.bot.handle_update(msg(3, "@channel"))
    jobs = await _jobs(db)
    assert len(jobs) == 1 and jobs[0]["kind"] == "telegram_recent"
    assert json.loads(jobs[0]["args"]) == {"channel": "@channel"}


async def test_url_file_requires_premium_and_validates_url(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(msg(1, BTN_URL_FILE))
    refusal = h.delivery.last(500)
    assert "ویژه کاربران پریمیوم" in refusal["text"]
    assert _buttons(refusal["keyboard"])[0]["callback_data"] == "menu:buy"
    assert await db.get_session(500, 500) is None
    assert await _jobs(db) == []

    await h.quota.grant_premium(500, days=30, source="test", reference="ref-1")
    await h.bot.handle_update(msg(2, BTN_URL_FILE))
    assert (await db.get_session(500, 500))["action"] == "url_file"
    await h.bot.handle_update(msg(3, "example.com/file.pdf"))
    assert "شروع شود" in h.delivery.last(500)["text"]
    assert await _jobs(db) == []
    assert await db.get_session(500, 500) is None

    await h.bot.handle_update(msg(4, BTN_URL_FILE))
    await h.bot.handle_update(msg(5, "https://example.com/file.pdf"))
    jobs = await _jobs(db)
    assert len(jobs) == 1
    assert jobs[0]["kind"] == "url_file" and jobs[0]["lane"] == "download"
    assert json.loads(jobs[0]["args"]) == {"url": "https://example.com/file.pdf"}


async def test_read_page_and_github_and_youtube_sessions(db: Database, make_bot) -> None:
    h = make_bot()
    await db.set_setting("active_jobs_per_user", 10)
    await db.execute(
        "INSERT INTO channels(kind, title, ref, url, enabled, position) VALUES('featured', 'کانال ویژه', '@feat', 'https://ble.ir/feat', 1, 0)"
    )
    await h.bot.handle_update(cb(1, "menu:featured"))
    featured = h.delivery.last(500)
    assert "کانال‌های پیشنهادی" in featured["text"]
    assert any(b.get("url") == "https://ble.ir/feat" for b in _buttons(featured["keyboard"]))

    await h.bot.handle_update(msg(2, BTN_READ_PAGE))
    await h.bot.handle_update(msg(3, "https://example.com/article"))
    jobs = await _jobs(db)
    assert jobs[-1]["kind"] == "webpage" and json.loads(jobs[-1]["args"]) == {"url": "https://example.com/article"}

    await h.bot.handle_update(msg(4, BTN_GITHUB))
    assert "بخش گیت‌هاب" in h.delivery.last(500)["text"]
    await h.bot.handle_update(cb(5, "ask:gh_search"))
    assert (await db.get_session(500, 500))["action"] == "gh_search"
    await h.bot.handle_update(msg(6, "telegram bot"))
    assert (await _jobs(db))[-1]["kind"] == "github_search"

    await h.bot.handle_update(cb(7, "ask:gh_repo_input"))
    await h.bot.handle_update(msg(8, "not a repo"))
    assert "owner/repo" in h.delivery.last(500)["text"]
    assert (await _jobs(db))[-1]["kind"] == "github_search"
    assert await db.get_session(500, 500) is None
    await h.bot.handle_update(cb(9, "ask:gh_repo_input"))
    await h.bot.handle_update(msg(10, "python/cpython"))
    assert (await _jobs(db))[-1]["kind"] == "github_repo"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"repo": "python/cpython"}

    await h.bot.handle_update(cb(11, "ask:yt_channel_search"))
    await h.bot.handle_update(msg(12, "veritasium"))
    assert (await _jobs(db))[-1]["kind"] == "youtube_channel_search"

    await h.bot.handle_update(cb(13, "ask:nope"))
    assert h.answers()[-1]["text"] == "گزینه نامعتبر است."
    assert await db.get_session(500, 500) is None


async def test_quota_limit_upsell_keyboard(db: Database, make_bot) -> None:
    h = make_bot()
    await db.set_setting("free_search_limit", 0)
    await h.bot.handle_update(msg(1, BTN_WEB_SEARCH))
    await h.bot.handle_update(msg(2, "تست"))
    refusal = h.delivery.last(500)
    assert "سهم جستجوی رایگان" in refusal["text"]
    assert _buttons(refusal["keyboard"])[0]["callback_data"] == "menu:buy"
    assert await _jobs(db) == []


async def test_support_ticket_flow(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(cb(1, "ask:support_message"))
    assert "ارسال پیام به پشتیبانی" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(2, "مشکل در دانلود دارم"))
    created = h.delivery.last(500)
    assert "ثبت شد" in created["text"]
    assert _buttons(created["keyboard"])[0]["callback_data"] == "ticket:view:1"

    await h.bot.handle_update(cb(3, "support:list"))
    assert "تیکت‌های شما" in h.delivery.last(500)["text"]
    await h.bot.handle_update(cb(4, "ticket:view:1"))
    assert "مشکل در دانلود دارم" in h.delivery.last(500)["text"]
    await h.bot.handle_update(cb(5, "ticket:reply:1"))
    assert (await db.get_session(500, 500))["action"] == "support_reply"
    await h.bot.handle_update(msg(6, "پیگیری می‌کنم"))
    assert "پاسخ شما" in h.delivery.last(500)["text"]
    messages = await db.fetchall("SELECT * FROM ticket_messages WHERE ticket_id=1 ORDER BY id")
    assert [m["sender_role"] for m in messages] == ["user", "user"]

    await h.bot.handle_update(cb(7, "ticket:view:1", user_id=600))
    assert "تیکت پیدا نشد" in h.delivery.last(600)["text"]
    await h.bot.handle_update(cb(8, "ticket:reply:1", user_id=600))
    assert h.answers()[-1]["show_alert"] is True
    assert "در دسترس نیست" in str(h.answers()[-1]["text"])


async def test_plan_purchase_coupon_and_cancel_flow(db: Database, make_bot) -> None:
    h = make_bot()
    plan = await db.fetchone("SELECT * FROM plans WHERE active=1 ORDER BY id LIMIT 1")
    assert plan is not None
    plan_id = int(plan["id"])

    await h.bot.handle_update(cb(1, "menu:buy"))
    assert "اشتراک پریمیوم" in h.delivery.last(500)["text"]
    assert _buttons(h.delivery.last(500)["keyboard"])[0]["callback_data"] == f"plan:{plan_id}"

    await h.bot.handle_update(cb(2, f"plan:{plan_id}"))
    summary = h.delivery.last(500)
    assert "پیش‌فاکتور اشتراک" in summary["text"]
    summary_buttons = {b["callback_data"] for b in _buttons(summary["keyboard"])}
    order = await db.fetchone("SELECT * FROM orders ORDER BY created_at DESC LIMIT 1")
    assert order is not None and order["status"] == "pending"
    order_id = str(order["id"])
    assert f"pay:{order_id}" in summary_buttons
    assert f"coupon:{order_id}" in summary_buttons
    assert f"ordercancel:{order_id}" in summary_buttons

    await h.bot.handle_update(cb(3, f"pay:{order_id}"))
    assert h.answers()[-1]["show_alert"] is True
    assert "درگاه پرداخت هنوز پیکربندی نشده است" in str(h.answers()[-1]["text"])
    assert h.payments.invoices == []

    paying = make_bot(payment_provider_token="123:provider")
    await paying.bot.handle_update(cb(4, f"pay:{order_id}", user_id=500))
    assert paying.payments.invoices == [(500, order_id)]
    assert paying.answers()[-1]["text"] == "فاکتور پرداخت ارسال شد."
    await paying.bot.handle_update(cb(5, "pay:missing"))
    assert paying.answers()[-1]["show_alert"] is True
    assert "پیدا نشد" in str(paying.answers()[-1]["text"])

    await db.execute(
        "INSERT INTO coupons(code, percent, max_uses, used, active, created_at) VALUES('OFF20', 20, 5, 0, 1, ?)",
        (iso(),),
    )
    await h.bot.handle_update(cb(6, f"coupon:{order_id}"))
    assert (await db.get_session(500, 500))["action"] == "buy_coupon"
    await h.bot.handle_update(msg(7, "off20"))
    updated = h.delivery.last(500)["text"]
    assert "OFF20" in updated and "20٪" in updated
    stored = await h.quota.get_order(order_id)
    assert stored is not None and stored["coupon_code"] == "OFF20"
    assert int(stored["amount_irr"]) == max(1, round(int(plan["price_irr"]) * 80 / 100))

    await h.bot.handle_update(cb(8, f"coupon:{order_id}", user_id=600))
    assert h.answers()[-1]["show_alert"] is True

    await h.bot.handle_update(cb(9, f"ordercancel:{order_id}"))
    assert h.answers()[-1]["text"] == "سفارش لغو شد."
    stored = await h.quota.get_order(order_id)
    assert stored is not None and stored["status"] == "cancelled"
    edits = [payload for name, payload in h.api.calls if name == "edit_message_text"]
    assert any("سفارش لغو شد" in payload["text"] for payload in edits)

    await paying.bot.handle_update(cb(10, f"pay:{order_id}"))
    assert paying.answers()[-1]["show_alert"] is True
    assert "قابل پرداخت نیست" in str(paying.answers()[-1]["text"])

    await h.bot.handle_update(cb(11, "plan:abc"))
    assert h.answers()[-1]["text"] == "طرح نامعتبر است."
    await h.bot.handle_update(cb(12, "plan:99999"))
    assert h.answers()[-1]["show_alert"] is True


async def test_choice_callbacks_enqueue_jobs_and_reject_stale(db: Database, make_bot) -> None:
    h = make_bot()
    await db.set_setting("active_jobs_per_user", 10)
    await h.quota.grant_premium(500, days=30, source="test", reference="ref-choice")
    video = await db.add_choice(500, 500, "yt_video", {"url": "https://youtu.be/abc"})
    await h.bot.handle_update(cb(1, f"c:{video}:fmt"))
    assert h.answers()[-1]["text"] == "در حال دریافت کیفیت‌ها…"
    jobs = await _jobs(db)
    assert jobs[-1]["kind"] == "youtube_formats"
    assert json.loads(jobs[-1]["args"]) == {"url": "https://youtu.be/abc"}

    foreign = await db.add_choice(600, 600, "yt_video", {"url": "https://youtu.be/other"})
    await h.bot.handle_update(cb(2, f"c:{foreign}:fmt"))
    assert h.answers()[-1]["show_alert"] is True
    assert "منقضی" in str(h.answers()[-1]["text"])
    assert len(await _jobs(db)) == 1

    await h.bot.handle_update(cb(3, "c:onlytoken"))
    assert h.answers()[-1]["text"] == "دکمه نامعتبر است."

    channel = await db.add_choice(500, 500, "yt_channel", {"url": "https://youtube.com/@x"})
    await h.bot.handle_update(cb(4, f"c:{channel}:recent"))
    assert (await _jobs(db))[-1]["kind"] == "youtube_channel_recent"

    channel_page = await db.add_choice(500, 500, "yt_channel", {"url": "https://youtube.com/@x", "page": 2})
    await h.bot.handle_update(cb(11, f"c:{channel_page}:page"))
    assert h.answers()[-1]["text"] == "در حال دریافت صفحه…"
    assert (await _jobs(db))[-1]["kind"] == "youtube_channel_recent_page"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"channel": "https://youtube.com/@x", "page": 2}
    channel_search = await db.add_choice(500, 500, "yt_channel_search", {"query": "tech", "page": 3})
    await h.bot.handle_update(cb(12, f"c:{channel_search}:page"))
    assert h.answers()[-1]["text"] == "در حال دریافت صفحه…"
    assert (await _jobs(db))[-1]["kind"] == "youtube_channel_search_page"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"query": "tech", "page": 3}

    fmt = await db.add_choice(500, 500, "yt_format", {"url": "https://youtu.be/abc", "format_id": "18", "kind": "video"})
    await h.bot.handle_update(cb(5, f"c:{fmt}:dl"))
    jobs = await _jobs(db)
    assert jobs[-1]["kind"] == "youtube_download"
    assert json.loads(jobs[-1]["args"])["format_id"] == "18"

    repo = await db.add_choice(500, 500, "gh_repo", {"repo": "python/cpython"})
    await h.bot.handle_update(cb(6, f"c:{repo}:zip"))
    assert (await _jobs(db))[-1]["kind"] == "github_zip"
    repo = await db.add_choice(500, 500, "gh_repo", {"repo": "python/cpython"})
    await h.bot.handle_update(cb(7, f"c:{repo}:releases"))
    assert (await _jobs(db))[-1]["kind"] == "github_releases"
    repo = await db.add_choice(500, 500, "gh_repo", {"repo": "python/cpython"})
    await h.bot.handle_update(cb(8, f"c:{repo}:open"))
    assert (await _jobs(db))[-1]["kind"] == "github_repo"

    browse = await db.add_choice(500, 500, "gh_browse", {"repo": "python/cpython", "path": "Lib"})
    await h.bot.handle_update(cb(9, f"c:{browse}:open"))
    jobs = await _jobs(db)
    assert jobs[-1]["kind"] == "github_browse"
    assert json.loads(jobs[-1]["args"]) == {"repo": "python/cpython", "path": "Lib"}

    asset = await db.add_choice(500, 500, "gh_asset", {"url": "https://example.com/a.zip", "name": "a.zip"})
    await h.bot.handle_update(cb(10, f"c:{asset}:dl"))
    assert (await _jobs(db))[-1]["kind"] == "github_asset"

    weird = await db.add_choice(500, 500, "other", {})
    await h.bot.handle_update(cb(13, f"c:{weird}:dl"))
    assert h.answers()[-1]["text"] == "این گزینه معتبر نیست."


async def test_job_cancel_noop_stale_and_session_cancel(db: Database, make_bot) -> None:
    h = make_bot()
    token = await db.add_choice(500, 500, "yt_video", {"url": "https://youtu.be/abc"})
    await h.bot.handle_update(cb(1, f"c:{token}:fmt"))
    job_id = (await _jobs(db))[0]["id"]

    await h.bot.handle_update(cb(2, f"job:cancel:{job_id}"))
    assert h.manager.cancelled == [(job_id, 500)]
    assert h.answers()[-1]["text"] == h.manager.cancel_result

    await h.bot.handle_update(cb(3, "noop"))
    assert h.answers()[-1]["text"] is None

    await h.bot.handle_update(cb(4, "unknown:data"))
    assert h.answers()[-1]["text"] == "این دکمه دیگر معتبر نیست."

    await db.set_session(500, 500, "web_search", {}, ttl=900)
    await h.bot.handle_update(cb(5, "cancel:session"))
    assert await db.get_session(500, 500) is None
    assert h.answers()[-1]["text"] == "لغو شد."
    edits = [payload for name, payload in h.api.calls if name == "edit_message_text"]
    assert edits and "لغو شد" in edits[-1]["text"]

    await h.bot.handle_update(cb(6, "adm:home"))
    assert h.answers()[-1]["show_alert"] is True
    assert "دسترسی ندارید" in str(h.answers()[-1]["text"])


async def test_menu_status_callback(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(cb(1, "menu:status"))
    assert "حساب من" in h.delivery.last(500)["text"]
    status_buttons = [b["callback_data"] for b in _buttons(h.delivery.last(500)["keyboard"])]
    assert "menu:buy" in status_buttons and "menu:status" in status_buttons
    assert "adm:home" not in status_buttons


async def test_account_and_support_menu_buttons(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(msg(1, BTN_ACCOUNT))
    assert "حساب من" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(2, BTN_BUY))
    assert "اشتراک پریمیوم" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(3, BTN_SUPPORT))
    assert "پشتیبانی" in h.delivery.last(500)["text"]
    await h.bot.handle_update(msg(4, BTN_YT_CHANNEL))
    submenu = h.delivery.last(500)
    assert "کانال‌های یوتیوب" in submenu["text"]
    actions = {b["callback_data"] for b in _buttons(submenu["keyboard"])}
    assert {"ask:yt_channel_recent", "ask:yt_channel_search", "menu:featured"} <= actions


async def test_unknown_command_from_owner_shows_admin_in_keyboard(make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(msg(1, "/nope", user_id=900001))
    labels = [b["text"] for b in _buttons(h.delivery.last(900001)["keyboard"])]
    assert BTN_ADMIN in labels


async def test_github_url_input_and_new_callbacks(db: Database, make_bot) -> None:
    h = make_bot()
    await db.set_setting("active_jobs_per_user", 20)

    await h.bot.handle_update(cb(1, "ask:gh_repo_input"))
    await h.bot.handle_update(msg(2, "https://github.com/python/cpython"))
    assert (await _jobs(db))[-1]["kind"] == "github_repo"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"repo": "python/cpython"}

    await h.bot.handle_update(cb(3, "ask:gh_repo_input"))
    await h.bot.handle_update(msg(4, "https://github.com/python/cpython/releases"))
    assert (await _jobs(db))[-1]["kind"] == "github_releases"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"repo": "python/cpython"}

    await h.bot.handle_update(cb(5, "ask:gh_repo_input"))
    await h.bot.handle_update(msg(6, "https://github.com/python/cpython/releases/tag/v3.12.0"))
    assert (await _jobs(db))[-1]["kind"] == "github_release"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"repo": "python/cpython", "tag": "v3.12.0"}

    await h.bot.handle_update(cb(7, "ask:gh_repo_input"))
    await h.bot.handle_update(msg(8, "github.com/python/cpython/tree/main/Lib/json"))
    assert (await _jobs(db))[-1]["kind"] == "github_browse"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"repo": "python/cpython", "path": "Lib/json"}

    count = len(await _jobs(db))
    await h.bot.handle_update(cb(9, "ask:gh_repo_input"))
    await h.bot.handle_update(msg(10, "https://github.com/python"))
    assert "owner/repo" in h.delivery.last(500)["text"]
    assert len(await _jobs(db)) == count

    await h.bot.handle_update(cb(11, "ask:gh_search"))
    await h.bot.handle_update(msg(12, "https://github.com/psf/requests"))
    assert (await _jobs(db))[-1]["kind"] == "github_repo"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"repo": "psf/requests"}

    page = await db.add_choice(500, 500, "yt_search", {"query": "python", "page": 2})
    await h.bot.handle_update(cb(13, f"c:{page}:page"))
    assert (await _jobs(db))[-1]["kind"] == "youtube_search_page"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"query": "python", "page": 2}

    release = await db.add_choice(500, 500, "gh_release", {"repo": "o/r", "tag": "v1"})
    await h.bot.handle_update(cb(14, f"c:{release}:open"))
    assert (await _jobs(db))[-1]["kind"] == "github_release"
    assert json.loads((await _jobs(db))[-1]["args"]) == {"repo": "o/r", "tag": "v1"}
