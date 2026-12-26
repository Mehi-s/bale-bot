from __future__ import annotations

import time
from typing import Any

from bale_bot.storage import Database
from bale_bot.util import iso

OWNER = 900001
ADMIN = 700
SUPPORT = 800
USER = 500


def msg(
    update_id: int,
    text: str,
    *,
    user_id: int = OWNER,
    first_name: str = "کاربر",
    username: str = "user",
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id, "first_name": first_name, "username": username},
            "chat": {"id": user_id, "type": "private"},
            "text": text,
        },
    }


def cb(update_id: int, data: str, *, user_id: int = OWNER, message_id: int = 77) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": user_id, "first_name": "کاربر"},
            "message": {"message_id": message_id, "chat": {"id": user_id, "type": "private"}},
            "data": data,
        },
    }


def _buttons(keyboard: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not keyboard:
        return []
    rows = keyboard.get("inline_keyboard") or keyboard.get("keyboard") or []
    return [button for row in rows for button in row if button]


def _find(h, chat_id: int, needle: str) -> dict[str, Any]:
    matches = [item for item in h.delivery.sent if item["chat_id"] == chat_id and needle in item["text"]]
    assert matches, f"no message to {chat_id} containing {needle!r}"
    return matches[-1]


async def _grant_role(db: Database, user_id: int, role: str) -> None:
    await db.ensure_user(user_id, f"u{user_id}", f"کاربر {user_id}")
    await db.execute(
        "INSERT INTO admin_members(user_id, role, granted_by, created_at) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET role=excluded.role",
        (user_id, role, OWNER, iso()),
    )


async def test_roles_and_admin_home_by_role(db: Database, make_bot) -> None:
    h = make_bot()
    await _grant_role(db, ADMIN, "admin")
    await _grant_role(db, SUPPORT, "support")
    admin = h.bot.admin
    assert await admin.role_for(OWNER) == "owner"
    assert await admin.role_for(ADMIN) == "admin"
    assert await admin.role_for(SUPPORT) == "support"
    assert await admin.role_for(USER) is None

    await h.bot.handle_update(msg(1, "/admin", user_id=USER))
    assert "دسترسی به پنل مدیریت ندارید" in h.delivery.last(USER)["text"]

    await h.bot.handle_update(msg(2, "/admin", user_id=OWNER))
    owner_home = h.delivery.last(OWNER)
    assert "پنل مدیریت ربات" in owner_home["text"] and "مالک" in owner_home["text"]
    owner_actions = {b["callback_data"] for b in _buttons(owner_home["keyboard"])}
    assert {"adm:admins", "adm:backup", "adm:settings", "adm:users", "adm:ads", "adm:bcasts"} <= owner_actions

    await h.bot.handle_update(msg(3, "/admin", user_id=ADMIN))
    admin_actions = {b["callback_data"] for b in _buttons(h.delivery.last(ADMIN)["keyboard"])}
    assert "adm:admins" not in admin_actions
    assert {"adm:settings", "adm:backup", "adm:plans"} <= admin_actions

    await h.bot.handle_update(msg(4, "/admin", user_id=SUPPORT))
    support_home = h.delivery.last(SUPPORT)
    support_actions = {b["callback_data"] for b in _buttons(support_home["keyboard"])}
    assert "adm:tickets" in support_actions
    assert "adm:settings" not in support_actions and "adm:users" not in support_actions
    assert "پشتیبان" in support_home["text"]


async def test_admin_callback_authorization_matrix(db: Database, make_bot) -> None:
    h = make_bot()
    await _grant_role(db, ADMIN, "admin")
    await _grant_role(db, SUPPORT, "support")

    await h.bot.handle_update(cb(1, "adm:home", user_id=USER))
    assert h.answers()[-1]["show_alert"] is True
    assert "دسترسی ندارید" in str(h.answers()[-1]["text"])

    await h.bot.handle_update(cb(2, "adm:settings", user_id=SUPPORT))
    assert h.answers()[-1]["show_alert"] is True
    assert "پشتیبان در دسترس نیست" in str(h.answers()[-1]["text"])

    await h.bot.handle_update(cb(3, "adm:dash", user_id=SUPPORT))
    assert h.answers()[-1]["show_alert"] is False
    assert "پنل مدیریت ربات" in h.delivery.last(SUPPORT)["text"]

    await h.bot.handle_update(cb(4, "adm:settings", user_id=ADMIN))
    assert h.answers()[-1]["show_alert"] is False
    assert "تنظیمات" in h.delivery.last(ADMIN)["text"]

    for update_id, data in enumerate(
        ["adm:bnow", "adm:admins", "adm:aadd", "adm:asetrole:500:admin", "adm:arm:700", "adm:bsnaps"],
        start=10,
    ):
        before = len(h.delivery.sent)
        await h.bot.handle_update(cb(update_id, data, user_id=ADMIN))
        assert h.answers()[-1]["show_alert"] is True, data
        assert "فقط برای مالک" in str(h.answers()[-1]["text"])
        assert len(h.delivery.sent) == before

    # support can open tickets but not privileged actions
    await h.bot.handle_update(cb(20, "adm:tickets", user_id=SUPPORT))
    assert "تیکت" in h.delivery.last(SUPPORT)["text"]
    await h.bot.handle_update(cb(21, "adm:treply:1", user_id=SUPPORT))
    assert "پیدا نشد" in h.delivery.last(SUPPORT)["text"]


async def test_owner_settings_edit_validation(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(cb(1, "adm:edit:free_search_limit"))
    prompt = h.delivery.last(OWNER)
    assert "ویرایش تنظیم" in prompt["text"]
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_setting"

    await h.bot.handle_update(msg(2, "abc"))
    assert "عدد صحیح" in h.delivery.last(OWNER)["text"]
    assert await db.get_setting("free_search_limit") == 5
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_setting"

    await h.bot.handle_update(msg(3, "۲۰"))
    assert _find(h, OWNER, "ذخیره شد")
    assert await db.get_setting("free_search_limit") == 20
    assert await db.get_session(OWNER, OWNER) is None
    audit = await db.fetchone("SELECT * FROM audit WHERE action='admin.setting' ORDER BY id DESC LIMIT 1")
    assert audit is not None and audit["target"] == "free_search_limit"

    await h.bot.handle_update(cb(4, "adm:edit:active_jobs_per_user"))
    await h.bot.handle_update(msg(5, "99"))
    assert "بین" in h.delivery.last(OWNER)["text"]
    assert await db.get_setting("active_jobs_per_user") == 2

    await h.bot.handle_update(cb(6, "adm:edit:maintenance"))
    await h.bot.handle_update(msg(7, "روشن"))
    assert await db.get_setting("maintenance") is True

    await h.bot.handle_update(cb(8, "adm:edit:allowed_qualities"))
    await h.bot.handle_update(msg(9, "1080, 720, 999"))
    assert "کیفیت" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(10, "۱۰۸۰، ۷۲۰"))
    assert await db.get_setting("allowed_qualities") == "720,1080"

    await h.bot.handle_update(cb(11, "adm:edit:nope"))
    assert "تنظیم ناشناخته" in h.delivery.last(OWNER)["text"]


async def test_owner_plan_and_coupon_management(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(cb(1, "adm:padd"))
    assert "افزودن طرح" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(2, "بدون جداکننده"))
    assert "قالب نامعتبر" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(3, "اشتراک ویژه | 200000 | 60 | 3000"))
    assert _find(h, OWNER, "اضافه شد") and "اشتراک ویژه" in _find(h, OWNER, "طرح‌های اشتراک")["text"]
    plan = await db.fetchone("SELECT * FROM plans WHERE title='اشتراک ویژه'")
    assert plan is not None
    assert (int(plan["price_irr"]), int(plan["days"]), int(plan["traffic_mb"]), int(plan["active"])) == (200000, 60, 3000, 1)
    plan_id = int(plan["id"])
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.plan.add' AND target=?", (str(plan_id),)) is not None

    await h.bot.handle_update(cb(4, f"adm:ptoggle:{plan_id}"))
    plan = await db.fetchone("SELECT * FROM plans WHERE id=?", (plan_id,))
    assert plan is not None and int(plan["active"]) == 0
    await h.bot.handle_update(cb(5, f"adm:ptoggle:{plan_id}"))
    plan = await db.fetchone("SELECT * FROM plans WHERE id=?", (plan_id,))
    assert plan is not None and int(plan["active"]) == 1

    await h.bot.handle_update(cb(6, f"adm:pedit:{plan_id}"))
    await h.bot.handle_update(msg(7, "اشتراک ویرایش‌شده | 150000 | 45 | 2500"))
    plan = await db.fetchone("SELECT * FROM plans WHERE id=?", (plan_id,))
    assert plan is not None
    assert (plan["title"], int(plan["price_irr"]), int(plan["days"]), int(plan["traffic_mb"])) == (
        "اشتراک ویرایش‌شده", 150000, 45, 2500,
    )
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.plan.edit'") is not None

    await h.bot.handle_update(cb(8, f"adm:pdel:{plan_id}"))
    assert await db.fetchone("SELECT * FROM plans WHERE id=?", (plan_id,)) is None
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.plan.delete'") is not None

    await h.bot.handle_update(cb(9, "adm:cadd"))
    await h.bot.handle_update(msg(10, "off30 | 30 | 10 | 0"))
    assert _find(h, OWNER, "ساخته شد")
    coupon = await db.fetchone("SELECT * FROM coupons WHERE code='OFF30'")
    assert coupon is not None
    assert (int(coupon["percent"]), int(coupon["max_uses"]), int(coupon["used"]), coupon["expires_at"]) == (30, 10, 0, None)
    await h.bot.handle_update(cb(11, "adm:cadd"))
    await h.bot.handle_update(msg(12, "OFF30 | 10 | 5 | 0"))
    assert "از قبل وجود دارد" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(13, "adm:ctoggle:OFF30"))
    coupon = await db.fetchone("SELECT * FROM coupons WHERE code='OFF30'")
    assert coupon is not None and int(coupon["active"]) == 0
    await h.bot.handle_update(cb(14, "adm:cdel:OFF30"))
    assert await db.fetchone("SELECT * FROM coupons WHERE code='OFF30'") is None
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.coupon.add'") is not None


async def test_owner_user_management_flow(db: Database, make_bot) -> None:
    h = make_bot()
    await db.ensure_user(600, "reza", "رضا")
    await h.bot.handle_update(cb(1, "adm:users"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_users_search"
    await h.bot.handle_update(msg(2, "رضا"))
    results = h.delivery.last(OWNER)
    assert "نتایج جستجو" in results["text"]
    assert any(b["callback_data"] == "adm:u:600" for b in _buttons(results["keyboard"]))
    assert await db.get_session(OWNER, OWNER) is None

    await h.bot.handle_update(msg(3, "600", user_id=USER))  # regular user cannot use admin search
    await h.bot.handle_update(cb(4, "adm:ulist:0"))
    assert "کاربران" in h.delivery.last(OWNER)["text"]

    await h.bot.handle_update(cb(5, "adm:u:600"))
    card = h.delivery.last(OWNER)
    assert "رضا" in card["text"] and "کاربر عادی" in card["text"]
    assert any(b["callback_data"] == "adm:uacts:600" for b in _buttons(card["keyboard"]))
    await h.bot.handle_update(cb(6, "adm:u:999999"))
    assert "کاربر پیدا نشد" in h.delivery.last(OWNER)["text"]

    await h.bot.handle_update(cb(7, "adm:uban:600"))
    user = await db.get_user(600)
    assert user is not None and user["banned_at"]
    assert _find(h, OWNER, "مسدود شد")
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.user.ban' AND target='600'") is not None
    await h.bot.handle_update(cb(8, "adm:uunban:600"))
    user = await db.get_user(600)
    assert user is not None and user["banned_at"] is None
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.user.unban'") is not None

    await h.bot.handle_update(cb(9, "adm:ugrant:600"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_grant"
    await h.bot.handle_update(msg(10, "نامعتبر"))
    assert "قالب نامعتبر" in h.delivery.last(OWNER)["text"]
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_grant"
    await h.bot.handle_update(msg(11, "30 1500"))
    assert _find(h, OWNER, "فعال شد")
    assert await h.quota.premium_active(600) is True
    user = await db.get_user(600)
    assert user is not None and int(user["premium_daily_mb"]) == 1500
    assert "اشتراک پریمیوم شما فعال شد" in h.delivery.last(600)["text"]
    audit = await db.fetchone("SELECT * FROM audit WHERE action='admin.user.grant'")
    assert audit is not None and audit["target"] == "600"

    await h.bot.handle_update(cb(12, "adm:urevoke:600"))
    assert await h.quota.premium_active(600) is False
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.user.revoke'") is not None

    await h.bot.handle_update(cb(13, "adm:utraffic:600"))
    await h.bot.handle_update(msg(14, "۲۵۰"))
    user = await db.get_user(600)
    assert user is not None and int(user["traffic_bytes"]) == 250 * 1024 * 1024
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.user.traffic'") is not None
    await h.bot.handle_update(cb(15, "adm:ureset:600"))
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.user.reset'") is not None

    await h.bot.handle_update(cb(16, "adm:uroles:600"))
    assert "نقش‌های مدیریتی" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(17, "adm:asetrole:600:support"))
    row = await db.fetchone("SELECT * FROM admin_members WHERE user_id=600")
    assert row is not None and row["role"] == "support"
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.role.set' AND target='600'") is not None
    await h.bot.handle_update(cb(18, "adm:arm:600"))
    assert await db.fetchone("SELECT * FROM admin_members WHERE user_id=600") is None
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.role.remove'") is not None

    await h.bot.handle_update(cb(19, f"adm:uroles:{OWNER}"))
    assert "OWNER_IDS" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(20, f"adm:asetrole:{OWNER}:admin"))
    assert "OWNER_IDS" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(21, f"adm:arm:{OWNER}"))
    assert "مالک قابل حذف نیست" in h.delivery.last(OWNER)["text"]

    await h.bot.handle_update(cb(22, "adm:admins"))
    assert "کادر مدیریت" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(23, "adm:adminadd"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_admin_add"
    await h.bot.handle_update(msg(24, "notanid admin"))
    assert "شناسه کاربر باید عددی باشد" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(25, "777 support"))
    assert _find(h, OWNER, "افزوده شد")
    row = await db.fetchone("SELECT * FROM admin_members WHERE user_id=777")
    assert row is not None and row["role"] == "support"
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.role.add' AND target='777'") is not None


async def test_owner_channel_management_and_cache_invalidation(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(cb(1, "adm:chadd"))
    assert "افزودن کانال" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(2, "bad | عنوان | @x"))
    assert "نوع کانال" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(3, "mandatory | عنوان | plainname"))
    assert "@username" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(4, "featured | عنوان | @x | ftp://bad"))
    assert "http://" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(5, "mandatory | کانال اجباری | @mand | https://ble.ir/mand"))
    assert _find(h, OWNER, "اضافه شد")
    channel = await db.fetchone("SELECT * FROM channels WHERE kind='mandatory' AND ref='@mand'")
    assert channel is not None and int(channel["enabled"]) == 1
    channel_id = int(channel["id"])
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.channel.add'") is not None

    h.bot._join_cache[USER] = (time.monotonic() + 100, True)
    await h.bot.handle_update(cb(6, f"adm:chtoggle:{channel_id}"))
    channel = await db.fetchone("SELECT * FROM channels WHERE id=?", (channel_id,))
    assert channel is not None and int(channel["enabled"]) == 0
    assert h.bot._join_cache == {}
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.channel.toggle'") is not None

    await h.bot.handle_update(cb(7, f"adm:chdel:{channel_id}"))
    assert await db.fetchone("SELECT * FROM channels WHERE id=?", (channel_id,)) is None
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.channel.delete'") is not None


async def test_support_and_owner_ticket_handling(db: Database, make_bot) -> None:
    h = make_bot()
    await _grant_role(db, SUPPORT, "support")
    await db.ensure_user(USER, "ali", "علی")
    await h.bot.handle_update(cb(1, "ask:support_message", user_id=USER))
    await h.bot.handle_update(msg(2, "مشکل فنی", user_id=USER))
    assert "ثبت شد" in h.delivery.last(USER)["text"]

    await h.bot.handle_update(cb(3, "adm:tickets", user_id=SUPPORT))
    tickets = h.delivery.last(SUPPORT)
    assert "تیکت‌های باز" in tickets["text"] and "1" in tickets["text"]
    assert any(b["callback_data"] == "adm:tview:1" for b in _buttons(tickets["keyboard"]))

    await h.bot.handle_update(cb(4, "adm:tview:1", user_id=SUPPORT))
    view = h.delivery.last(SUPPORT)
    assert "مشکل فنی" in view["text"]
    view_actions = {b["callback_data"] for b in _buttons(view["keyboard"])}
    assert "adm:treply:1" in view_actions and "adm:tclose:1" not in view_actions

    await h.bot.handle_update(cb(5, "adm:treply:1", user_id=SUPPORT))
    assert (await db.get_session(SUPPORT, SUPPORT))["action"] == "adm_ticket_reply"
    await h.bot.handle_update(msg(6, "پاسخ پشتیبانی", user_id=SUPPORT))
    assert _find(h, SUPPORT, "پاسخ ثبت شد")
    reply_dm = h.delivery.last(USER)
    assert "پاسخ پشتیبانی — تیکت #1" in reply_dm["text"] and "پاسخ پشتیبانی" in reply_dm["text"]
    msgs = await db.fetchall("SELECT * FROM ticket_messages WHERE ticket_id=1 ORDER BY id")
    assert [m["sender_role"] for m in msgs] == ["user", "admin"]
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.ticket.reply'") is not None

    await h.bot.handle_update(cb(7, "adm:tclose:1", user_id=SUPPORT))
    assert h.answers()[-1]["show_alert"] is True

    await h.bot.handle_update(cb(8, "adm:tclose:1", user_id=OWNER))
    ticket = await db.fetchone("SELECT * FROM tickets WHERE id=1")
    assert ticket is not None and ticket["status"] == "closed"
    assert "بسته شد" in h.delivery.last(USER)["text"]
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.ticket.close'") is not None

    await h.bot.handle_update(cb(9, "adm:tview:1", user_id=SUPPORT))
    closed_view = h.delivery.last(SUPPORT)
    closed_actions = {b["callback_data"] for b in _buttons(closed_view["keyboard"])}
    assert "adm:treply:1" not in closed_actions


async def test_backup_panel_manual_backup_listing_and_restore_flow(
    db: Database, make_bot, monkeypatch
) -> None:
    h = make_bot()
    await _grant_role(db, ADMIN, "admin")
    h.backups.configured = True
    h.backups.snapshots = [{"name": "20261226T000000Z-r1-abcdef.snap.enc", "size": 1024}]

    await h.bot.handle_update(cb(1, "adm:backup"))
    panel = h.delivery.last(OWNER)
    assert "پیکربندی‌شده" in panel["text"]
    panel_actions = {b["callback_data"] for b in _buttons(panel["keyboard"])}
    assert {"adm:bnow", "adm:bsnaps"} <= panel_actions
    # backup actions are owner-only
    await h.bot.handle_update(cb(2, "adm:backup", user_id=ADMIN))
    assert h.answers()[-1]["show_alert"] is True
    assert "فقط برای مالک" in str(h.answers()[-1]["text"])
    assert not any(item["chat_id"] == ADMIN for item in h.delivery.sent)

    await h.bot.handle_update(cb(3, "adm:bnow"))
    await h.drain()
    assert "پشتیبان با موفقیت ساخته شد" in h.delivery.last(OWNER)["text"]
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.backup.now'") is not None

    await h.bot.handle_update(cb(4, "adm:bsnaps"))
    listing = h.delivery.last(OWNER)
    assert "20261226T000000Z-r1-abcdef.snap.enc" in listing["text"]
    restore_buttons = [b for b in _buttons(listing["keyboard"]) if b["callback_data"].endswith(":r1")]
    assert len(restore_buttons) == 1
    token = restore_buttons[0]["callback_data"].split(":")[1]

    await h.bot.handle_update(cb(5, "adm:bsnaps", user_id=ADMIN))
    assert h.answers()[-1]["show_alert"] is True
    assert "فقط برای مالک" in str(h.answers()[-1]["text"])
    assert not any(item["chat_id"] == ADMIN for item in h.delivery.sent)

    # a non-owner admin replaying the owner's callback token is rejected
    await h.bot.handle_update(cb(6, f"c:{token}:r1", user_id=ADMIN))
    assert h.answers()[-1]["show_alert"] is True
    assert "منقضی" in str(h.answers()[-1]["text"])
    assert h.backups.restore_requested is False

    await h.bot.handle_update(cb(7, f"c:{token}:r1"))
    assert h.answers()[-1]["text"] == "تأیید نهایی لازم است."
    warning = h.delivery.last(OWNER)
    assert "تأیید بازگردانی" in warning["text"] and "20261226T000000Z-r1-abcdef.snap.enc" in warning["text"]
    confirm = [b for b in _buttons(warning["keyboard"]) if b["callback_data"].endswith(":r2")]
    assert len(confirm) == 1
    confirm_token = confirm[0]["callback_data"].split(":")[1]

    # direct guard: only owner role may execute the restore choice
    other = make_bot()
    recorder: list[tuple[str | None, bool]] = []

    async def answer(text: str | None = None, alert: bool = False) -> None:
        recorder.append((text, alert))

    await other.bot.admin.handle_choice(
        {}, {"id": "x", "kind": "adm_restore", "payload": {"name": "snap.snap.enc"}}, "r2", ADMIN, ADMIN, 77, answer, "admin"
    )
    assert recorder[-1][1] is True and "فقط برای مالک" in str(recorder[-1][0])
    assert other.backups.restore_requested is False

    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("bale_bot.admin.asyncio.sleep", fast_sleep)
    await h.bot.handle_update(cb(8, f"c:{confirm_token}:r2"))
    await h.drain()
    final = h.delivery.last(OWNER)
    assert "آماده بازگردانی شد" in final["text"]
    assert "20261226T000000Z-r1-abcdef.snap.enc-restored" in final["text"]
    assert h.bot._stop_event.is_set()

    failed = make_bot()
    failed.backups.configured = True
    failed.backups.snapshots = [{"name": "bad.snap.enc", "size": 10}]
    failed.backups.restore_error = RuntimeError("snapshot invalid")
    await failed.bot.handle_update(cb(9, "adm:bsnaps"))
    token = [b for b in _buttons(failed.delivery.last(OWNER)["keyboard"]) if b["callback_data"].endswith(":r1")][0][
        "callback_data"
    ].split(":")[1]
    await failed.bot.handle_update(cb(10, f"c:{token}:r1"))
    token2 = [b for b in _buttons(failed.delivery.last(OWNER)["keyboard"]) if b["callback_data"].endswith(":r2")][0][
        "callback_data"
    ].split(":")[1]
    await failed.bot.handle_update(cb(11, f"c:{token2}:r2"))
    await failed.drain()
    assert "بازگردانی ناموفق بود" in failed.delivery.last(OWNER)["text"]
    assert failed.bot._stop_event.is_set() is False
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.backup.restore_failed'") is not None

    failed.backups.backup_error = RuntimeError("github down")
    await failed.bot.handle_update(cb(12, "adm:bnow"))
    await failed.drain()
    assert "پشتیبان‌گیری ناموفق بود" in failed.delivery.last(OWNER)["text"]


async def test_owner_jobs_orders_and_payment_actions(db: Database, make_bot) -> None:
    h = make_bot()
    await db.ensure_user(USER, "ali", "علی")
    plan = await db.fetchone("SELECT * FROM plans WHERE active=1 ORDER BY id LIMIT 1")
    assert plan is not None
    order = await h.quota.create_order(USER, int(plan["id"]))
    order_id = str(order["id"])

    token = await db.add_choice(USER, USER, "yt_video", {"url": "https://youtu.be/abc"})
    await h.bot.handle_update(cb(1, f"c:{token}:fmt", user_id=USER))
    job = (await db.fetchall("SELECT * FROM jobs ORDER BY rowid"))[0]
    job_id = str(job["id"])

    await h.bot.handle_update(cb(2, "adm:jobs"))
    jobs_view = h.delivery.last(OWNER)
    assert "youtube_formats" in jobs_view["text"]
    assert any(b["callback_data"] == f"adm:jcancel:{job_id}" for b in _buttons(jobs_view["keyboard"]))
    await h.bot.handle_update(cb(3, f"adm:jcancel:{job_id}"))
    assert h.manager.cancelled == [(job_id, USER)]
    assert _find(h, OWNER, h.manager.cancel_result)
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.job.cancel'") is not None
    await h.bot.handle_update(cb(4, "adm:jcancel:missing"))
    assert "کار پیدا نشد" in h.delivery.last(OWNER)["text"]

    await h.bot.handle_update(cb(5, "adm:orders"))
    orders_view = h.delivery.last(OWNER)
    assert order_id in orders_view["text"]
    assert any(b["callback_data"] == f"adm:oview:{order_id}" for b in _buttons(orders_view["keyboard"]))
    await h.bot.handle_update(cb(6, f"adm:oview:{order_id}"))
    view = h.delivery.last(OWNER)
    assert "سفارش" in view["text"] and "pending" in view["text"]
    view_actions = {b["callback_data"] for b in _buttons(view["keyboard"])}
    assert {f"adm:orecon:{order_id}", f"adm:omanual:{order_id}"} <= view_actions

    await h.bot.handle_update(cb(7, f"adm:orecon:{order_id}"))
    await h.drain()
    assert h.payments.reconcile_calls == [(order_id, OWNER)]
    assert "استعلام انجام شد" in h.delivery.last(OWNER)["text"]
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.order.reconcile_request'") is not None

    await h.bot.handle_update(cb(8, f"adm:omanual:{order_id}"))
    await h.drain()
    assert h.payments.manual_calls == [(order_id, OWNER)]
    assert "فعال‌سازی دستی" in h.delivery.last(OWNER)["text"]
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.order.manual_request'") is not None

    await h.bot.handle_update(cb(9, "adm:oview:missing"))
    assert "سفارش پیدا نشد" in h.delivery.last(OWNER)["text"]


async def test_owner_ads_and_broadcasts_flows(db: Database, make_bot) -> None:
    h = make_bot()
    await h.bot.handle_update(cb(1, "adm:ads"))
    assert "تبلیغات" in h.delivery.last(OWNER)["text"]

    await h.bot.handle_update(cb(2, "adm:aadd"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_ad_content"
    await h.bot.handle_update(msg(3, "تبلیغ تست"))
    stage2 = h.delivery.last(OWNER)
    assert "مرحله ۲ از ۲" in stage2["text"] and "تبلیغ تست" in stage2["text"]
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_ad_meta"
    await h.bot.handle_update(msg(4, "free | 2 | نامعتبر"))
    assert "هر دو" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(5, "bogus | 2"))
    assert "مخاطب" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(6, "free | 2 | عضویت در کانال | https://ble.ir/example"))
    assert _find(h, OWNER, "ساخته و فعال شد")
    ad = await db.fetchone("SELECT * FROM ads ORDER BY id DESC LIMIT 1")
    assert ad is not None
    assert (ad["audience"], int(ad["frequency_per_day"]), ad["button_text"], ad["button_url"]) == (
        "free", 2, "عضویت در کانال", "https://ble.ir/example",
    )
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.ad.create'") is not None
    ad_id = int(ad["id"])

    await h.bot.handle_update(cb(7, f"adm:atoggle:{ad_id}"))
    ad = await db.fetchone("SELECT * FROM ads WHERE id=?", (ad_id,))
    assert ad is not None and int(ad["active"]) == 0
    await h.bot.handle_update(cb(8, f"adm:atoggle:{ad_id}"))
    ad = await db.fetchone("SELECT * FROM ads WHERE id=?", (ad_id,))
    assert ad is not None and int(ad["active"]) == 1
    await h.bot.handle_update(cb(9, f"adm:aarchive:{ad_id}"))
    ad = await db.fetchone("SELECT * FROM ads WHERE id=?", (ad_id,))
    assert ad is not None and int(ad["archived"]) == 1 and int(ad["active"]) == 0
    await h.bot.handle_update(cb(10, f"adm:adel:{ad_id}"))
    assert await db.fetchone("SELECT * FROM ads WHERE id=?", (ad_id,)) is None
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.ad.adel'") is not None

    await h.bot.handle_update(cb(11, "adm:bcasts"))
    assert "ارسال گروهی" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(12, "adm:badd"))
    await h.bot.handle_update(msg(13, "پیام گروهی تست", first_name="مالک"))
    audience_prompt = h.delivery.last(OWNER)
    assert "مرحله ۲ از ۲" in audience_prompt["text"]
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_bc_aud"
    await h.bot.handle_update(cb(14, "adm:bcaud:all"))
    assert "پیام گروهی" in h.delivery.last(OWNER)["text"]
    assert h.broadcasts.created and h.broadcasts.created[0]["audience"] == "all"
    assert h.broadcasts.created[0]["text"] == "پیام گروهی تست"
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.broadcast.create'") is not None
    assert await db.get_session(OWNER, OWNER) is None

    await h.bot.handle_update(cb(15, "adm:bcaud:all"))
    assert "منقضی شده" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(16, "adm:bpause:1"))
    await h.bot.handle_update(cb(17, "adm:bresume:1"))
    await h.bot.handle_update(cb(18, "adm:bcancel:1"))
    assert h.broadcasts.statuses == [(1, "pause"), (1, "resume"), (1, "cancel")]
    assert await db.fetchone("SELECT * FROM audit WHERE action='admin.broadcast.cancel'") is not None
    await h.bot.handle_update(cb(19, "adm:bview:999"))
    assert "ارسال پیدا نشد" in h.delivery.last(OWNER)["text"]

    await db.execute(
        "INSERT INTO broadcasts(created_by, content_type, text, audience, status, created_at, updated_at) "
        "VALUES(?, 'text', 'پیام گروهی تست', 'all', 'running', ?, ?)",
        (OWNER, iso(), iso()),
    )
    await h.bot.handle_update(cb(20, "adm:bview:1"))
    view = h.delivery.last(OWNER)["text"]
    assert "ارسال #1" in view and "running" in view and "پیام گروهی تست" in view


async def test_owner_audit_health_and_unknown_actions(db: Database, make_bot) -> None:
    h = make_bot()
    await db.audit(OWNER, "test.event", "target-1", info="x")
    await h.bot.handle_update(cb(1, "adm:audit"))
    assert "test.event" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(2, "adm:health"))
    health = h.delivery.last(OWNER)["text"]
    assert "سلامت سرویس‌ها" in health and "پرداخت: غیرفعال" in health
    await h.bot.handle_update(cb(3, "adm:nonsense"))
    assert "عملیات ناشناخته" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(cb(4, "adm:exit"))
    assert "خارج شدید" in h.delivery.last(OWNER)["text"]


async def test_admin_invalid_session_text_and_slash_escape(db: Database, make_bot) -> None:
    h = make_bot()
    await db.set_session(OWNER, OWNER, "adm_something_else", {}, ttl=900)
    await h.bot.handle_update(msg(1, "متن"))
    assert "جلسه نامعتبر" in h.delivery.last(OWNER)["text"]
    assert await db.get_session(OWNER, OWNER) is None

    await h.bot.handle_update(cb(2, "adm:users"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_users_search"
    await h.bot.handle_update(msg(3, "/menu"))
    assert "لغو شد" in h.delivery.last(OWNER)["text"]
    assert await db.get_session(OWNER, OWNER) is None
    await h.bot.handle_update(msg(4, "/menu"))
    assert "منوی اصلی" in h.delivery.last(OWNER)["text"]

    await h.bot.handle_update(cb(4, "adm:users"))
    await h.bot.handle_update(msg(5, "/admin"))
    assert "پنل مدیریت ربات" in h.delivery.last(OWNER)["text"]
    assert await db.get_session(OWNER, OWNER) is None


async def test_quota_order_payload_roundtrip(db: Database, make_bot) -> None:
    h = make_bot()
    await db.ensure_user(USER, "ali", "علی")
    plan = await db.fetchone("SELECT * FROM plans WHERE active=1 ORDER BY id LIMIT 1")
    assert plan is not None
    order = await h.quota.create_order(USER, int(plan["id"]))
    stored = await h.quota.get_order(order["id"])
    assert stored is not None and stored["payload"] == order["payload"]
    assert order["payload"].startswith(f"ord:{order['id']}:")
