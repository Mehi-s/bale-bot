from __future__ import annotations

from typing import Any

from bale_bot.services.errors import ServiceError
from bale_bot.storage import Database
from bale_bot.util import iso

OWNER = 900001
ADMIN = 700
SUPPORT = 800


def msg(update_id: int, text: str, *, user_id: int = OWNER) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id, "first_name": "کاربر", "username": "user"},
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


def _button_with_text(message: dict[str, Any], needle: str) -> dict[str, Any]:
    buttons = [button for button in _buttons(message["keyboard"]) if needle in button["text"]]
    assert buttons, (
        f"no button containing {needle!r} in {[b['text'] for b in _buttons(message['keyboard'])]}"
    )
    return buttons[0]


async def _grant_role(db: Database, user_id: int, role: str) -> None:
    await db.ensure_user(user_id, f"u{user_id}", f"کاربر {user_id}")
    await db.execute(
        "INSERT INTO admin_members(user_id, role, granted_by, created_at) VALUES(?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET role=excluded.role",
        (user_id, role, OWNER, iso()),
    )


class FakeAdminGithub:
    def __init__(self) -> None:
        self.repo = "Mehi-s/bale-bot"
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.files: dict[str, str] = {
            "README.md": "# Bot\n",
            "scripts/tool.py": "print(1)\n",
            ".github/workflows/run-bot.yml": "name: Bot\n",
        }
        self.shas: dict[str, str] = {
            path: f"sha-{index}" for index, path in enumerate(self.files, start=1)
        }
        self.conflicts: set[str] = set()
        self.workflows: list[dict[str, Any]] = [
            {
                "id": 5,
                "name": "Bale Bot Runner",
                "path": ".github/workflows/run-bot.yml",
                "state": "active",
                "html_url": "https://github.com/Mehi-s/bale-bot/actions/workflows/run-bot.yml",
            },
            {
                "id": 6,
                "name": "Tests",
                "path": ".github/workflows/tests.yml",
                "state": "disabled_manually",
                "html_url": "https://github.com/Mehi-s/bale-bot/actions/workflows/tests.yml",
            },
        ]
        self.runs: list[dict[str, Any]] = [
            {
                "id": 100,
                "run_number": 7,
                "status": "in_progress",
                "conclusion": "",
                "branch": "main",
                "event": "workflow_dispatch",
                "title": "manual run",
                "created_at": "2026-12-26T10:00:00Z",
                "html_url": "https://github.com/Mehi-s/bale-bot/actions/runs/100",
                "actor": "Mehi-s",
            }
        ]
        self.secrets: dict[str, dict[str, str]] = {
            "BALE_BOT_TOKEN": {"name": "BALE_BOT_TOKEN", "updated_at": "2026-12-26T00:00:00Z"},
            "OLD_SECRET": {"name": "OLD_SECRET", "updated_at": "2026-12-25T00:00:00Z"},
        }
        self.secret_values: dict[str, str] = {}
        self.token = True
        self.secrets_token = True
        self.errors: dict[str, Exception] = {}
        self.counter = 0

    def _maybe_error(self, name: str) -> None:
        error = self.errors.get(name)
        if error is not None:
            raise error

    def admin_status(self) -> dict[str, Any]:
        return {"repo": self.repo, "token": self.token, "secrets_token": self.secrets_token}

    async def admin_repo_info(self) -> dict[str, Any]:
        self._maybe_error("repo_info")
        return {
            "full_name": self.repo,
            "default_branch": "main",
            "private": False,
            "description": "",
            "html_url": f"https://github.com/{self.repo}",
            "pushed_at": "",
            "can_push": True,
            "can_admin": True,
        }

    async def admin_list_dir(self, path: str = "") -> list[dict[str, Any]]:
        self._maybe_error("list_dir")
        prefix = path + "/" if path else ""
        entries: dict[str, dict[str, Any]] = {}
        for file_path, content in self.files.items():
            if not file_path.startswith(prefix):
                continue
            rest = file_path[len(prefix) :]
            if not rest:
                continue
            if "/" in rest:
                name = rest.split("/", 1)[0]
                entries[name] = {
                    "name": name,
                    "type": "dir",
                    "path": prefix + name,
                    "size": 0,
                    "sha": "dir",
                }
            else:
                entries[rest] = {
                    "name": rest,
                    "type": "file",
                    "path": file_path,
                    "size": len(content.encode("utf-8")),
                    "sha": self.shas.get(file_path, "sha"),
                }
        return sorted(
            entries.values(), key=lambda item: (0 if item["type"] == "dir" else 1, item["name"])
        )

    async def admin_get_file(self, path: str) -> dict[str, Any]:
        self._maybe_error("get_file")
        if path in self.files:
            content = self.files[path]
            return {
                "path": path,
                "sha": self.shas.get(path, "sha"),
                "size": len(content.encode("utf-8")),
                "content": content,
                "html_url": f"https://github.com/{self.repo}/blob/main/{path}",
            }
        if any(file_path.startswith(path + "/") for file_path in self.files):
            raise ServiceError("این مسیر یک پوشه است.", code="is_dir")
        raise ServiceError("مورد درخواستی در گیت‌هاب پیدا نشد.", code="not_found")

    async def admin_save_file(
        self,
        path: str,
        content: str,
        *,
        sha: str | None = None,
        message: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            ("save", {"path": path, "content": content, "sha": sha, "message": message, "branch": branch})
        )
        self._maybe_error("save_file")
        if path in self.conflicts:
            raise ServiceError(
                "فایل یا workflow تغییر کرده است. صفحه را تازه کنید و دوباره تلاش کنید.",
                code="conflict",
            )
        if path in self.files and sha != self.shas.get(path):
            raise ServiceError("درخواست گیت‌هاب نامعتبر است: sha mismatch", code="invalid")
        self.counter += 1
        self.files[path] = content
        self.shas[path] = f"newsha-{self.counter}"
        return {
            "path": path,
            "sha": self.shas[path],
            "commit": f"commit{self.counter}abcdef",
            "html_url": "",
        }

    async def admin_delete_file(
        self, path: str, sha: str, *, message: str | None = None, branch: str | None = None
    ) -> dict[str, Any]:
        self.calls.append(("delete", {"path": path, "sha": sha, "message": message, "branch": branch}))
        self._maybe_error("delete_file")
        if path not in self.files or sha != self.shas.get(path):
            raise ServiceError(
                "فایل یا workflow تغییر کرده است. صفحه را تازه کنید و دوباره تلاش کنید.",
                code="conflict",
            )
        del self.files[path]
        self.shas.pop(path, None)
        return {"path": path, "commit": "deletecommit", "html_url": ""}

    async def admin_list_workflows(self) -> list[dict[str, Any]]:
        self._maybe_error("list_workflows")
        return [dict(item) for item in self.workflows]

    async def admin_get_workflow(self, workflow_id: int) -> dict[str, Any]:
        self._maybe_error("get_workflow")
        for item in self.workflows:
            if item["id"] == workflow_id:
                return dict(item)
        raise ServiceError("مورد درخواستی در گیت‌هاب پیدا نشد.", code="not_found")

    async def admin_workflow_runs(self, workflow_id: int, limit: int = 5) -> list[dict[str, Any]]:
        self._maybe_error("workflow_runs")
        return [dict(item) for item in self.runs[:limit]]

    async def admin_workflow_dispatch(
        self, workflow_id: int, ref: str, inputs: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.calls.append(("dispatch", {"workflow_id": workflow_id, "ref": ref, "inputs": inputs}))
        self._maybe_error("dispatch")
        return {"ref": ref}

    async def admin_workflow_toggle(self, workflow_id: int, *, enable: bool) -> dict[str, Any]:
        self.calls.append(("toggle", {"workflow_id": workflow_id, "enable": enable}))
        self._maybe_error("toggle")
        for item in self.workflows:
            if item["id"] == workflow_id:
                item["state"] = "active" if enable else "disabled_manually"
        return {"enabled": enable}

    async def admin_cancel_run(self, run_id: int) -> dict[str, Any]:
        self.calls.append(("cancel", {"run_id": run_id}))
        self._maybe_error("cancel")
        return {"run_id": run_id}

    async def admin_list_secrets(self) -> dict[str, Any]:
        self._maybe_error("list_secrets")
        items = sorted(self.secrets.values(), key=lambda item: item["name"].casefold())
        return {"total_count": len(items), "secrets": [dict(item) for item in items]}

    async def admin_set_secret(self, name: str, value: str) -> dict[str, Any]:
        self.calls.append(("set_secret", {"name": name}))
        self._maybe_error("set_secret")
        self.secret_values[name] = value
        self.secrets[name] = {"name": name, "updated_at": "2026-12-27T00:00:00Z"}
        return {"name": name}

    async def admin_delete_secret(self, name: str) -> dict[str, Any]:
        self.calls.append(("delete_secret", {"name": name}))
        self._maybe_error("delete_secret")
        self.secrets.pop(name, None)
        return {"name": name}


async def test_github_admin_owner_only_and_panel(db: Database, make_bot) -> None:
    h = make_bot()
    fake = FakeAdminGithub()
    h.bot.admin.github = fake
    await _grant_role(db, ADMIN, "admin")
    await _grant_role(db, SUPPORT, "support")

    await h.bot.handle_update(msg(1, "/admin", user_id=OWNER))
    owner_actions = {b["callback_data"] for b in _buttons(h.delivery.last(OWNER)["keyboard"])}
    assert "adm:gh" in owner_actions
    await h.bot.handle_update(msg(2, "/admin", user_id=ADMIN))
    admin_actions = {b["callback_data"] for b in _buttons(h.delivery.last(ADMIN)["keyboard"])}
    assert "adm:gh" not in admin_actions

    for update_id, data, user_id, needle in (
        (3, "adm:gh", ADMIN, "فقط برای مالک"),
        (4, "adm:ghrepo", ADMIN, "فقط برای مالک"),
        (5, "adm:ghws:0", ADMIN, "فقط برای مالک"),
        (6, "adm:ghsec:0", ADMIN, "فقط برای مالک"),
        (7, "adm:gh", SUPPORT, "پشتیبان در دسترس نیست"),
    ):
        before = len(h.delivery.sent)
        await h.bot.handle_update(cb(update_id, data, user_id=user_id))
        assert h.answers()[-1]["show_alert"] is True
        assert needle in str(h.answers()[-1]["text"])
        assert len(h.delivery.sent) == before

    recorder: list[tuple[str | None, bool]] = []

    async def answer(text: str | None = None, alert: bool = False) -> None:
        recorder.append((text, alert))

    await h.bot.admin.handle_choice(
        {},
        {"id": "ghx", "kind": "adm_gh", "payload": {"op": "dir", "path": ""}},
        "open",
        ADMIN,
        ADMIN,
        77,
        answer,
        "admin",
    )
    assert recorder[-1][1] is True and "فقط برای مالک" in str(recorder[-1][0])

    await h.bot.handle_update(cb(8, "adm:gh"))
    panel = h.delivery.last(OWNER)
    assert "مدیریت مخزن و اکشن‌های گیت‌هاب" in panel["text"]
    assert "Mehi-s/bale-bot" in panel["text"]
    assert "✅ ثبت شده" in panel["text"]
    panel_actions = {b["callback_data"] for b in _buttons(panel["keyboard"])}
    assert {"adm:ghrepo", "adm:ghws:0", "adm:ghsec:0", "adm:home"} <= panel_actions


async def test_github_admin_repo_browse_edit_create_and_delete(db: Database, make_bot) -> None:
    h = make_bot()
    fake = FakeAdminGithub()
    h.bot.admin.github = fake

    await h.bot.handle_update(cb(1, "adm:ghrepo"))
    root = h.delivery.last(OWNER)
    assert "README.md" in root["text"] and "scripts" in root["text"]

    scripts_btn = _button_with_text(root, "scripts")
    await h.bot.handle_update(cb(2, scripts_btn["callback_data"]))
    assert "tool.py" in h.delivery.last(OWNER)["text"]

    file_btn = _button_with_text(h.delivery.last(OWNER), "tool.py")
    await h.bot.handle_update(cb(3, file_btn["callback_data"]))
    file_view = h.delivery.last(OWNER)
    assert "جزئیات فایل" in file_view["text"] and "print(1)" in file_view["text"]
    edit_btn = _button_with_text(file_view, "ویرایش")
    delete_btn = _button_with_text(file_view, "حذف")
    assert edit_btn["callback_data"].split(":")[-1] == "edit"
    assert delete_btn["callback_data"].split(":")[-1] == "del"

    await h.bot.handle_update(cb(4, edit_btn["callback_data"]))
    edit_prompt = h.delivery.last(OWNER)
    assert "ویرایش فایل" in edit_prompt["text"]
    session = await db.get_session(OWNER, OWNER)
    assert session and session["action"] == "adm_gh_edit"
    old_sha = session["payload"]["sha"]

    await h.bot.handle_update(msg(5, "print('edited')\n"))
    assert fake.files["scripts/tool.py"] == "print('edited')\n"
    assert await db.get_session(OWNER, OWNER) is None
    save_call = [call for name, call in fake.calls if name == "save"][-1]
    assert save_call["sha"] == old_sha
    assert "به‌روزرسانی شد" in h.delivery.last(OWNER)["text"]
    audit_row = await db.fetchone(
        "SELECT * FROM audit WHERE action='admin.github.file.update' AND target='scripts/tool.py'"
    )
    assert audit_row is not None

    # create a new file and reject an existing path
    await h.bot.handle_update(cb(6, "adm:ghrepo"))
    new_btn = _button_with_text(h.delivery.last(OWNER), "فایل جدید")
    assert new_btn["callback_data"].split(":")[-1] == "new"
    await h.bot.handle_update(cb(7, new_btn["callback_data"]))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_new_path"
    await h.bot.handle_update(msg(8, "scripts/new.py"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_new_content"
    await h.bot.handle_update(msg(9, "داده\nline2"))
    assert fake.files["scripts/new.py"] == "داده\nline2"
    assert await db.get_session(OWNER, OWNER) is None
    assert (
        await db.fetchone(
            "SELECT * FROM audit WHERE action='admin.github.file.create' AND target='scripts/new.py'"
        )
        is not None
    )
    assert "ساخته شد" in h.delivery.last(OWNER)["text"]

    await h.bot.handle_update(cb(10, "adm:ghrepo"))
    new_btn = _button_with_text(h.delivery.last(OWNER), "فایل جدید")
    await h.bot.handle_update(cb(11, new_btn["callback_data"]))
    await h.bot.handle_update(msg(12, "README.md"))
    assert "از قبل وجود دارد" in h.delivery.last(OWNER)["text"]
    assert fake.files["README.md"] == "# Bot\n"
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_new_path"

    # invalid path and /cancel inside content session
    await h.bot.handle_update(msg(13, "../escape.txt"))
    assert "مسیر فایل معتبر نیست" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(14, "notes.txt"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_new_content"
    await h.bot.handle_update(msg(15, "/cancel"))
    assert await db.get_session(OWNER, OWNER) is None
    assert "لغو شد" in h.delivery.last(OWNER)["text"]
    assert "notes.txt" not in fake.files

    # content starting with slash is not treated as cancel
    await h.bot.handle_update(cb(16, "adm:ghrepo"))
    await h.bot.handle_update(
        cb(17, _button_with_text(h.delivery.last(OWNER), "فایل جدید")["callback_data"])
    )
    await h.bot.handle_update(msg(18, "slash.txt"))
    await h.bot.handle_update(msg(19, "/not-a-command"))
    assert fake.files["slash.txt"] == "/not-a-command"

    # delete with confirmation
    await h.bot.handle_update(cb(20, "adm:ghrepo"))
    readme_btn = _button_with_text(h.delivery.last(OWNER), "README.md")
    await h.bot.handle_update(cb(21, readme_btn["callback_data"]))
    await h.bot.handle_update(cb(22, _button_with_text(h.delivery.last(OWNER), "حذف")["callback_data"]))
    warning = h.delivery.last(OWNER)
    assert "تأیید حذف فایل" in warning["text"] and "README.md" in warning["text"]
    confirm_btn = _button_with_text(warning, "تأیید حذف فایل")
    assert confirm_btn["callback_data"].split(":")[-1] == "del2"
    await h.bot.handle_update(cb(23, confirm_btn["callback_data"]))
    assert "README.md" not in fake.files
    assert (
        await db.fetchone(
            "SELECT * FROM audit WHERE action='admin.github.file.delete' AND target='README.md'"
        )
        is not None
    )
    assert "حذف شد" in h.delivery.last(OWNER)["text"]

    # conflict while editing clears session and asks to reopen
    await h.bot.handle_update(cb(24, "adm:ghrepo"))
    scripts_btn = _button_with_text(h.delivery.last(OWNER), "scripts")
    await h.bot.handle_update(cb(25, scripts_btn["callback_data"]))
    await h.bot.handle_update(
        cb(26, _button_with_text(h.delivery.last(OWNER), "tool.py")["callback_data"])
    )
    await h.bot.handle_update(
        cb(27, _button_with_text(h.delivery.last(OWNER), "ویرایش")["callback_data"])
    )
    fake.conflicts.add("scripts/tool.py")
    await h.bot.handle_update(msg(28, "changed"))
    assert "تغییر کرده است" in h.delivery.last(OWNER)["text"]
    assert await db.get_session(OWNER, OWNER) is None


async def test_github_admin_workflow_actions(db: Database, make_bot) -> None:
    h = make_bot()
    fake = FakeAdminGithub()
    h.bot.admin.github = fake

    await h.bot.handle_update(cb(1, "adm:ghws:0"))
    listing = h.delivery.last(OWNER)
    assert "Bale Bot Runner" in listing["text"] and "Tests" in listing["text"]
    assert "فعال" in listing["text"] and "غیرفعال" in listing["text"]
    wf_btn = _button_with_text(listing, "Bale Bot Runner")

    await h.bot.handle_update(cb(2, wf_btn["callback_data"]))
    detail = h.delivery.last(OWNER)
    assert "اجراهای اخیر" in detail["text"] and "#7" in detail["text"]
    assert "in_progress" in detail["text"]
    run_btn = _button_with_text(detail, "اجرا")
    toggle_btn = _button_with_text(detail, "غیرفعال‌سازی")
    cancel_btn = _button_with_text(detail, "لغو اجرای")
    assert run_btn["callback_data"].split(":")[-1] == "run"
    assert toggle_btn["callback_data"].split(":")[-1] == "toggle"
    assert cancel_btn["callback_data"].split(":")[-1] == "cancel"

    # dispatch with explicit inputs
    await h.bot.handle_update(cb(3, run_btn["callback_data"]))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_run"
    assert "اجرای workflow" in h.delivery.last(OWNER)["text"]
    await h.bot.handle_update(msg(4, 'main {"reason":"test","flag":true,"count":2}'))
    dispatch_call = [call for name, call in fake.calls if name == "dispatch"][-1]
    assert dispatch_call == {
        "workflow_id": 5,
        "ref": "main",
        "inputs": {"reason": "test", "flag": "true", "count": "2"},
    }
    assert await db.get_session(OWNER, OWNER) is None
    assert "درخواست اجرای workflow ثبت شد" in h.delivery.last(OWNER)["text"]
    assert (
        await db.fetchone(
            "SELECT * FROM audit WHERE action='admin.github.workflow.dispatch' AND target='5'"
        )
        is not None
    )

    # invalid JSON keeps session for retry, default branch via "-"
    refresh_button = _button_with_text(h.delivery.last(OWNER), "مشاهده workflow")
    await h.bot.handle_update(cb(5, refresh_button["callback_data"]))
    await h.bot.handle_update(
        cb(50, _button_with_text(h.delivery.last(OWNER), "▶️ اجرا")["callback_data"])
    )
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_run"
    await h.bot.handle_update(msg(6, "main {not json"))
    assert "ورودی‌های JSON معتبر نیست" in h.delivery.last(OWNER)["text"]
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_run"
    await h.bot.handle_update(msg(7, "-"))
    dispatch_call = [call for name, call in fake.calls if name == "dispatch"][-1]
    assert dispatch_call["ref"] == "main" and dispatch_call["inputs"] is None

    # toggle workflow
    await h.bot.handle_update(cb(8, toggle_btn["callback_data"]))
    toggle_call = [call for name, call in fake.calls if name == "toggle"][-1]
    assert toggle_call == {"workflow_id": 5, "enable": False}
    assert _find(h, OWNER, "غیرفعال شد")
    detail2 = h.delivery.last(OWNER)
    assert "وضعیت: غیرفعال" in detail2["text"]
    enable_btn = _button_with_text(detail2, "فعال‌سازی")
    await h.bot.handle_update(cb(9, enable_btn["callback_data"]))
    toggle_call = [call for name, call in fake.calls if name == "toggle"][-1]
    assert toggle_call == {"workflow_id": 5, "enable": True}
    assert _find(h, OWNER, "فعال شد")
    assert "وضعیت: فعال ✅" in h.delivery.last(OWNER)["text"]

    # cancel active run
    active_cancel = _button_with_text(h.delivery.last(OWNER), "لغو اجرای")
    await h.bot.handle_update(cb(10, active_cancel["callback_data"]))
    cancel_call = [call for name, call in fake.calls if name == "cancel"][-1]
    assert cancel_call == {"run_id": 100}
    assert _find(h, OWNER, "درخواست لغو اجرا")
    assert (
        await db.fetchone(
            "SELECT * FROM audit WHERE action='admin.github.run.cancel' AND target='100'"
        )
        is not None
    )

    # error message on list failure
    fake.errors["list_workflows"] = ServiceError(
        "دسترسی توکن مدیریت گیت‌هاب کافی نیست.", code="unauthorized"
    )
    await h.bot.handle_update(cb(11, "adm:ghws:0"))
    assert "دسترسی توکن مدیریت گیت‌هاب کافی نیست" in h.delivery.last(OWNER)["text"]


async def test_github_admin_secrets_flow_never_exposes_values(db: Database, make_bot) -> None:
    h = make_bot()
    fake = FakeAdminGithub()
    h.bot.admin.github = fake

    await h.bot.handle_update(cb(1, "adm:ghsec:0"))
    listing = h.delivery.last(OWNER)
    assert "BALE_BOT_TOKEN" in listing["text"] and "OLD_SECRET" in listing["text"]
    assert "مقادیر سکرت‌ها از گیت‌هاب خوانده نمی‌شوند" in listing["text"]
    assert any("افزودن سکرت" in b["text"] for b in _buttons(listing["keyboard"]))

    secret_btn = _button_with_text(listing, "BALE_BOT_TOKEN")
    await h.bot.handle_update(cb(2, secret_btn["callback_data"]))
    detail = h.delivery.last(OWNER)
    assert "مدیریت سکرت Actions" in detail["text"] and "BALE_BOT_TOKEN" in detail["text"]
    edit_btn = _button_with_text(detail, "جایگزینی مقدار")
    delete_btn = _button_with_text(detail, "حذف سکرت")
    assert edit_btn["callback_data"].split(":")[-1] == "edit"
    assert delete_btn["callback_data"].split(":")[-1] == "del"

    # replace value: user message is deleted, value never stored in audit/sent text/session
    await h.bot.handle_update(cb(3, edit_btn["callback_data"]))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_sec_value"
    secret_value = "very-secret-token-value-9f8e7d"
    update = msg(4, secret_value)
    update["message"]["message_id"] = 4242
    await h.bot.handle_update(update)
    assert fake.secret_values["BALE_BOT_TOKEN"] == secret_value
    assert ("delete_message", {"chat_id": OWNER, "message_id": 4242}) in h.api.calls
    assert await db.get_session(OWNER, OWNER) is None
    assert "سکرت با موفقیت ذخیره شد" in h.delivery.last(OWNER)["text"]
    assert secret_value not in "\n".join(h.delivery.texts())
    audit_rows = await db.fetchall("SELECT * FROM audit WHERE action='admin.github.secret.set'")
    assert audit_rows and audit_rows[-1]["target"] == "BALE_BOT_TOKEN"
    assert secret_value not in str(dict(audit_rows[-1]))
    assert all(secret_value not in str(dict(row)) for row in await db.fetchall("SELECT * FROM audit"))

    # add secret with validation
    await h.bot.handle_update(cb(5, "adm:ghsecadd"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_sec_name"
    await h.bot.handle_update(msg(6, "GITHUB_BAD"))
    assert "نام سکرت" in h.delivery.last(OWNER)["text"]
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_sec_name"
    await h.bot.handle_update(msg(7, "NEW_SECRET"))
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_sec_value"
    second_value = "another-secret-123"
    update = msg(8, second_value)
    update["message"]["message_id"] = 4343
    await h.bot.handle_update(update)
    assert fake.secret_values["NEW_SECRET"] == second_value
    assert ("delete_message", {"chat_id": OWNER, "message_id": 4343}) in h.api.calls
    assert second_value not in "\n".join(h.delivery.texts())
    assert second_value not in str([dict(row) for row in await db.fetchall("SELECT * FROM audit")])

    # service error keeps value out of output and shows friendly message
    await h.bot.handle_update(cb(9, "adm:ghsecadd"))
    await h.bot.handle_update(msg(10, "FAIL_SECRET"))
    fake.errors["set_secret"] = ServiceError(
        "دسترسی توکن مدیریت سکرت‌ها کافی نیست.", code="unauthorized"
    )
    error_value = "should-not-echo-xyz"
    update = msg(11, error_value)
    update["message"]["message_id"] = 4444
    await h.bot.handle_update(update)
    assert "دسترسی توکن مدیریت سکرت‌ها کافی نیست" in h.delivery.last(OWNER)["text"]
    assert error_value not in "\n".join(h.delivery.texts())
    assert (await db.get_session(OWNER, OWNER))["action"] == "adm_gh_sec_value"
    await h.bot.handle_update(msg(12, "/cancel"))
    assert await db.get_session(OWNER, OWNER) is None

    # delete secret with confirmation
    await h.bot.handle_update(cb(13, "adm:ghsec:0"))
    old_btn = _button_with_text(h.delivery.last(OWNER), "OLD_SECRET")
    await h.bot.handle_update(cb(14, old_btn["callback_data"]))
    await h.bot.handle_update(
        cb(15, _button_with_text(h.delivery.last(OWNER), "حذف سکرت")["callback_data"])
    )
    warning = h.delivery.last(OWNER)
    assert "تأیید حذف سکرت" in warning["text"] and "OLD_SECRET" in warning["text"]
    await h.bot.handle_update(
        cb(16, _button_with_text(warning, "تأیید حذف سکرت")["callback_data"])
    )
    assert "OLD_SECRET" not in fake.secrets
    assert "حذف شد" in h.delivery.last(OWNER)["text"]
    assert (
        await db.fetchone(
            "SELECT * FROM audit WHERE action='admin.github.secret.delete' AND target='OLD_SECRET'"
        )
        is not None
    )

    # missing secrets token error is shown
    h2 = make_bot()
    fake2 = FakeAdminGithub()
    fake2.errors["list_secrets"] = ServiceError(
        "توکن مدیریت سکرت‌ها ثبت نشده است. سکرت BOT_GITHUB_TOKEN را با دسترسی Secrets تنظیم کنید."
    )
    h2.bot.admin.github = fake2
    await h2.bot.handle_update(cb(17, "adm:ghsec:0"))
    assert "BOT_GITHUB_TOKEN" in h2.delivery.last(OWNER)["text"]
