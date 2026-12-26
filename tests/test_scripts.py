from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
import zipfile
from pathlib import Path

import dispatch_next
import publish_backup
import pytest
import reassemble as reassemble_mod
import restore_state
import state_snapshot
import watchdog
import yaml

from bale_bot.snapshot import decrypt_snapshot, verify_sqlite_bytes

ROOT = Path(__file__).resolve().parents[1]


def _sqlite_bytes(tmp_path: Path) -> bytes:
    path = tmp_path / "src.db"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE users(id INTEGER PRIMARY KEY, x TEXT);
            CREATE TABLE jobs(id TEXT PRIMARY KEY);
            CREATE TABLE orders(id TEXT PRIMARY KEY);
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO meta(key, value) VALUES('revision', '3');
            INSERT INTO users(id, x) VALUES(1, 'a');
            """
        )
        conn.commit()
    finally:
        conn.close()
    return path.read_bytes()


class FakeContent:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self, limit: int) -> bytes:
        return self._data[:limit]


class FakeResponse:
    def __init__(self, status: int = 200, data=None, content: bytes = b"", headers: dict | None = None) -> None:
        self.status = status
        self._data = data
        self._content = content
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self, errors: str = "replace") -> str:
        if self._data is not None:
            return json.dumps(self._data)
        return self._content.decode("utf-8", errors=errors)

    @property
    def content(self) -> FakeContent:
        return FakeContent(self._content)


class FakeSession:
    def __init__(self, routes: dict[str, FakeResponse]) -> None:
        self.routes = dict(sorted(routes.items(), key=lambda item: len(item[0]), reverse=True))
        self.requests: list[tuple[str, str, dict]] = []

    def _resolve(self, method: str, url: str) -> FakeResponse:
        if url in self.routes:
            return self.routes[url]
        for key, response in self.routes.items():
            if key in url:
                return response
        if method in {"PUT", "DELETE"}:
            return FakeResponse(status=200 if method == "PUT" else 204, data={})
        raise AssertionError(f"unexpected request {method} {url}")

    def get(self, url: str, **kwargs):
        self.requests.append(("GET", url, {}))
        return self._resolve("GET", url)

    def request(self, method: str, url: str, **kwargs):
        self.requests.append((method, url, dict(kwargs.get("json") or {})))
        return self._resolve(method, url)


def _encrypted(tmp_path: Path, key: str) -> tuple[bytes, bytes, dict]:
    source = tmp_path / "source.db"
    if not source.exists():
        source.write_bytes(_sqlite_bytes(tmp_path))
    from bale_bot.snapshot import encrypt_database_file

    data, envelope = encrypt_database_file(source, key, max_bytes=1024 * 1024)
    _, plain = decrypt_snapshot(data, [key], max_bytes=1024 * 1024)
    return data, plain, envelope


async def test_restore_from_repo_picks_newest_valid_snapshot(tmp_path: Path, fernet_key: str) -> None:
    data, plain, envelope = _encrypted(tmp_path, fernet_key)
    blob_url = f"{restore_state.API_ROOT}/repos/o/r/git/blobs/sha-1"
    session = FakeSession(
        {
            f"{restore_state.API_ROOT}/repos/o/r/contents/snapshots": FakeResponse(
                data=[
                    {"type": "file", "name": "20260102T000000Z-r3-abcdef.snap.enc", "sha": "sha-1", "size": len(data)},
                    {"type": "file", "name": "README.md", "sha": "sha-x", "size": 10},
                ]
            ),
            blob_url: FakeResponse(data={"encoding": "base64", "content": base64.b64encode(data).decode()}),
        }
    )
    result = await restore_state.restore_from_repo(
        session, repo="o/r", token="t", branch="state-backups", keys=[fernet_key], max_bytes=1024 * 1024
    )
    assert result is not None
    name, restored_plain, restored_envelope = result
    assert name == "20260102T000000Z-r3-abcdef.snap.enc"
    assert restored_plain == plain
    assert restored_envelope["sha256"] == envelope["sha256"]


async def test_restore_from_repo_fails_closed_when_snapshots_corrupt(tmp_path: Path, fernet_key: str) -> None:
    other = base64.urlsafe_b64encode(b"0" * 32).decode()
    session = FakeSession(
        {
            f"{restore_state.API_ROOT}/repos/o/r/contents/snapshots": FakeResponse(
                data=[{"type": "file", "name": "20260102T000000Z-r3-abcdef.snap.enc", "sha": "bad", "size": 20}]
            ),
            f"{restore_state.API_ROOT}/repos/o/r/git/blobs/bad": FakeResponse(
                data={"encoding": "base64", "content": base64.b64encode(b"corrupt-payload").decode()}
            ),
        }
    )
    with pytest.raises(restore_state.RestoreError):
        await restore_state.restore_from_repo(
            session, repo="o/r", token="t", branch="state-backups", keys=[fernet_key, other], max_bytes=1024 * 1024
        )


def _artifact_zip(data: bytes, name: str = "checkpoint/state.db.enc") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(name, data)
    return buffer.getvalue()


async def test_restore_from_artifacts_trusts_only_workflow_dispatch_runs(tmp_path: Path, fernet_key: str) -> None:
    data, plain, _ = _encrypted(tmp_path, fernet_key)
    zip_bytes = _artifact_zip(data)
    trusted_run = {
        "id": 77,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "repository": {"full_name": "o/r"},
        "head_repository": {"full_name": "o/r"},
        "path": ".github/workflows/run-bot.yml",
    }
    untrusted_run = dict(trusted_run, id=78, event="push")
    routes = {
        f"{restore_state.API_ROOT}/repos/o/r/actions/workflows/run-bot.yml": FakeResponse(
            data={"id": 5, "path": ".github/workflows/run-bot.yml"}
        ),
        "/actions/workflows/5/runs": FakeResponse(data={"workflow_runs": [untrusted_run]}),
    }
    session = FakeSession(routes)
    assert (
        await restore_state.restore_from_artifacts(
            session, repo="o/r", token="t", branch="main", keys=[fernet_key], max_bytes=1024 * 1024, workflow_file="run-bot.yml"
        )
        is None
    )

    routes["/actions/workflows/5/runs"] = FakeResponse(data={"workflow_runs": [untrusted_run, trusted_run]})
    routes[f"{restore_state.API_ROOT}/repos/o/r/actions/runs/77/artifacts?per_page=100"] = FakeResponse(
        data={
            "artifacts": [
                {"id": 9, "name": "bale-state-1-1-1", "expired": False, "created_at": "2026-01-02T00:00:00Z"},
                {"id": 10, "name": "bale-state-1-1-2", "expired": True, "created_at": "2026-01-03T00:00:00Z"},
                {"id": 11, "name": "other-artifact", "expired": False, "created_at": "2026-01-03T00:00:00Z"},
            ]
        }
    )
    routes[f"{restore_state.API_ROOT}/repos/o/r/actions/artifacts/9/zip"] = FakeResponse(content=zip_bytes)
    session = FakeSession(routes)
    result = await restore_state.restore_from_artifacts(
        session, repo="o/r", token="t", branch="main", keys=[fernet_key], max_bytes=1024 * 1024, workflow_file="run-bot.yml"
    )
    assert result is not None
    name, restored_plain, _ = result
    assert name == "bale-state-1-1-1"
    assert restored_plain == plain


def test_extract_artifact_checkpoint_rejects_unsafe_entries() -> None:
    payload = b"data"
    assert restore_state.extract_artifact_checkpoint(_artifact_zip(payload)) == payload
    assert restore_state.extract_artifact_checkpoint(_artifact_zip(payload, "state.db.enc")) == payload
    for bad in ("../checkpoint/state.db.enc", "checkpoint/../state.db.enc", "other/state.db.enc", "checkpoint/other.bin"):
        with pytest.raises(restore_state.RestoreError):
            restore_state.extract_artifact_checkpoint(_artifact_zip(payload, bad))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("checkpoint/state.db.enc", payload)
        bundle.writestr("checkpoint/extra.bin", payload)
    with pytest.raises(restore_state.RestoreError):
        restore_state.extract_artifact_checkpoint(buffer.getvalue())
    with pytest.raises(restore_state.RestoreError):
        restore_state.extract_artifact_checkpoint(b"not a zip")


async def test_restore_flow_default_branch_bootstrap_and_write(tmp_path: Path, fernet_key: str, monkeypatch) -> None:
    data, plain, _ = _encrypted(tmp_path, fernet_key)
    repo_meta = f"{restore_state.API_ROOT}/repos/o/r"
    routes = {repo_meta: FakeResponse(data={"full_name": "o/r", "default_branch": "main"})}
    session = FakeSession(routes)
    with pytest.raises(restore_state.RestoreError):
        await restore_state.restore(
            session, repo="o/r", token="t", keys=[fernet_key], ref="feature", dest=tmp_path / "state.db"
        )

    routes[f"{restore_state.API_ROOT}/repos/o/r/contents/snapshots"] = FakeResponse(status=404)
    routes[f"{restore_state.API_ROOT}/repos/o/r/actions/workflows/run-bot.yml"] = FakeResponse(status=404)
    session = FakeSession(routes)
    dest = tmp_path / "data" / "state.db"
    with pytest.raises(restore_state.RestoreError):
        await restore_state.restore(
            session, repo="o/r", token="t", keys=[fernet_key], ref="main", dest=dest, bootstrap=False
        )
    outcome = await restore_state.restore(
        session, repo="o/r", token="t", keys=[fernet_key], ref="main", dest=dest, bootstrap=True
    )
    assert outcome == "fresh"
    assert not dest.exists()

    # now restore a real snapshot and verify atomic write, .prev rotation and WAL cleanup
    routes[f"{restore_state.API_ROOT}/repos/o/r/contents/snapshots"] = FakeResponse(
        data=[{"type": "file", "name": "20260102T000000Z-r3-abcdef.snap.enc", "sha": "sha-1", "size": len(data)}]
    )
    routes[f"{restore_state.API_ROOT}/repos/o/r/git/blobs/sha-1"] = FakeResponse(
        data={"encoding": "base64", "content": base64.b64encode(data).decode()}
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"old-db")
    Path(str(dest) + "-wal").write_bytes(b"wal")
    session = FakeSession(routes)
    outcome = await restore_state.restore(
        session, repo="o/r", token="t", keys=[fernet_key], ref="main", dest=dest
    )
    assert outcome.startswith("restored:20260102T000000Z-r3-abcdef.snap.enc:")
    assert dest.read_bytes() == plain
    assert Path(str(dest) + ".prev").read_bytes() == b"old-db"
    assert not Path(str(dest) + "-wal").exists()


def test_restore_cli_env_guards(monkeypatch, capsys) -> None:
    monkeypatch.delenv("STATE_ENCRYPTION_KEY", raising=False)
    assert restore_state.main(["--dest", "x.db"]) == 2
    monkeypatch.setenv("STATE_ENCRYPTION_KEY", "invalid")
    assert restore_state.main(["--dest", "x.db"]) == 2


async def test_publish_backup_uploads_encrypted_and_prunes(tmp_path: Path, fernet_key: str) -> None:
    db_path = tmp_path / "state.db"
    db_path.write_bytes(_sqlite_bytes(tmp_path))
    existing = [
        {"type": "file", "name": f"202601{i:02d}T000000Z-r3-abcdef.snap.enc", "sha": f"sha-{i}"}
        for i in range(1, 17)
    ]
    routes = {
        f"{publish_backup.API_ROOT}/repos/o/r/git/ref/heads/state-backups": FakeResponse(data={"object": {"sha": "head"}}),
        f"{publish_backup.API_ROOT}/repos/o/r/contents/snapshots?ref=state-backups": FakeResponse(data=existing),
    }
    session = FakeSession(routes)
    info = await publish_backup.publish_from_database(
        db_path=db_path,
        key=fernet_key,
        repo="o/r",
        token="t",
        branch="state-backups",
        session=session,
    )
    assert info["size"] > 0 and info["pruned"] == 6
    put = [req for req in session.requests if req[0] == "PUT"]
    assert len(put) == 1 and "/contents/snapshots/" in put[0][1]
    uploaded = base64.b64decode(put[0][2]["content"])
    _, plain = decrypt_snapshot(uploaded, [fernet_key], max_bytes=1024 * 1024)
    verify_sqlite_bytes(plain)
    deletes = [req for req in session.requests if req[0] == "DELETE"]
    assert len(deletes) == 6
    deleted_names = {req[1].rsplit("/", 1)[-1] for req in deletes}
    assert "20260101T000000Z-r3-abcdef.snap.enc" in deleted_names
    assert "20260116T000000Z-r3-abcdef.snap.enc" not in deleted_names


async def test_publish_backup_creates_missing_branch(tmp_path: Path, fernet_key: str) -> None:
    db_path = tmp_path / "state.db"
    db_path.write_bytes(_sqlite_bytes(tmp_path))
    existing = [
        {"type": "file", "name": f"202601{i:02d}T000000Z-r3-abcdef.snap.enc", "sha": f"sha-{i}"}
        for i in range(1, 5)
    ]
    routes = {
        f"{publish_backup.API_ROOT}/repos/o/r/git/ref/heads/state-backups": FakeResponse(status=404),
        f"{publish_backup.API_ROOT}/repos/o/r/git/trees": FakeResponse(status=201, data={"sha": "empty-tree"}),
        f"{publish_backup.API_ROOT}/repos/o/r/git/commits": FakeResponse(status=201, data={"sha": "orphan-commit"}),
        f"{publish_backup.API_ROOT}/repos/o/r/git/refs": FakeResponse(status=201, data={}),
        f"{publish_backup.API_ROOT}/repos/o/r/contents/snapshots?ref=state-backups": FakeResponse(data=existing),
    }
    session = FakeSession(routes)
    info = await publish_backup.publish_from_database(
        db_path=db_path, key=fernet_key, repo="o/r", token="t", branch="state-backups", session=session
    )
    assert info["pruned"] == 0
    tree_posts = [req for req in session.requests if req[0] == "POST" and req[1].endswith("/git/trees")]
    assert len(tree_posts) == 1 and tree_posts[0][2] == {"tree": []}
    commit_posts = [req for req in session.requests if req[0] == "POST" and req[1].endswith("/git/commits")]
    assert len(commit_posts) == 1
    assert commit_posts[0][2]["tree"] == "empty-tree" and commit_posts[0][2]["parents"] == []
    posts = [req for req in session.requests if req[0] == "POST" and req[1].endswith("/git/refs")]
    assert len(posts) == 1 and posts[0][2]["ref"] == "refs/heads/state-backups"
    assert posts[0][2]["sha"] == "orphan-commit"


def test_state_snapshot_script_roundtrip(tmp_path: Path, fernet_key: str) -> None:
    db_path = tmp_path / "state.db"
    db_path.write_bytes(_sqlite_bytes(tmp_path))
    output = tmp_path / "checkpoint" / "state.db.enc"
    size = state_snapshot.write_snapshot(db_path, output, fernet_key, max_bytes=1024 * 1024)
    assert output.stat().st_size == size
    _, plain = decrypt_snapshot(output.read_bytes(), [fernet_key], max_bytes=1024 * 1024)
    verify_sqlite_bytes(plain)
    restored = tmp_path / "restored.db"
    restored.write_bytes(plain)
    conn = sqlite3.connect(restored)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='revision'").fetchone() == ("3",)
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone() == (1,)
    finally:
        conn.close()


def _dispatch_routes(active: bool, default_branch: str = "main") -> dict[str, FakeResponse]:
    runs = [{"id": 50, "status": "in_progress" if active else "completed"}]
    return {
        f"{dispatch_next.API_ROOT}/repos/o/r": FakeResponse(data={"full_name": "o/r", "default_branch": default_branch}),
        f"{dispatch_next.API_ROOT}/repos/o/r/actions/workflows/run-bot.yml": FakeResponse(
            data={"id": 5, "path": ".github/workflows/run-bot.yml"}
        ),
        f"{dispatch_next.API_ROOT}/repos/o/r/actions/workflows/5/runs": FakeResponse(data={"workflow_runs": runs}),
        f"{dispatch_next.API_ROOT}/repos/o/r/actions/workflows/run-bot.yml/dispatches": FakeResponse(status=204),
    }


async def test_dispatch_next_guards_and_dispatch() -> None:
    session = FakeSession(_dispatch_routes(active=True))
    outcome = await dispatch_next.dispatch_next(
        session, repo="o/r", token="t", ref="main", workflow_file="run-bot.yml", reason="test", current_run_id=None
    )
    assert outcome == "existing"
    assert not any(req[0] == "POST" for req in session.requests)

    session = FakeSession(_dispatch_routes(active=False))
    outcome = await dispatch_next.dispatch_next(
        session, repo="o/r", token="t", ref="main", workflow_file="run-bot.yml", reason="rollover", current_run_id=None
    )
    assert outcome == "dispatched"
    post = [req for req in session.requests if req[0] == "POST"]
    assert len(post) == 1 and post[0][2]["ref"] == "main"
    assert post[0][2]["inputs"]["reason"] == "rollover"

    session = FakeSession(_dispatch_routes(active=False))
    with pytest.raises(dispatch_next.DispatchError):
        await dispatch_next.dispatch_next(
            session, repo="o/r", token="t", ref="feature", workflow_file="run-bot.yml", reason="x", current_run_id=None
        )


def test_dispatch_cli_requires_enabled(monkeypatch, capsys) -> None:
    monkeypatch.setenv("BOT_ENABLED", "false")
    assert dispatch_next.main(["--repo", "o/r", "--ref", "main"]) == 0
    assert "skipping" in capsys.readouterr().out
    monkeypatch.setenv("BOT_ENABLED", "true")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert dispatch_next.main(["--repo", "o/r", "--ref", "main"]) == 2


def test_watchdog_evaluate_decisions() -> None:
    base = {"bot_enabled": True, "default_branch": "main", "ref": "main", "workflow_id": 5}
    assert watchdog.evaluate(**base, runs=[], dry_run=True) == "would-dispatch"
    assert watchdog.evaluate(**base, runs=[], dry_run=False) == "dispatch"
    assert watchdog.evaluate(**{**base, "bot_enabled": False}, runs=[]) == "disabled"
    assert watchdog.evaluate(**{**base, "ref": "dev"}, runs=[]) == "wrong-ref"
    assert watchdog.evaluate(**base, runs=[{"status": "in_progress"}]) == "existing"
    assert watchdog.evaluate(**base, runs=[{"status": "completed", "conclusion": "failure"}]) == "blocked"
    assert watchdog.evaluate(**base, runs=[{"status": "completed", "conclusion": "success"}], dry_run=True) == "would-dispatch"


def test_watchdog_dispatch_and_block(monkeypatch) -> None:
    calls: list[tuple[str, str, dict | None]] = []
    state = {"runs": [{"id": 1, "status": "completed", "conclusion": "success"}]}

    def fake_request(method, path, token, *, body=None, timeout=40):
        calls.append((method, path, body))
        if path == "/repos/o/r":
            return 200, {"full_name": "o/r", "default_branch": "main"}
        if path.startswith("/repos/o/r/actions/workflows/run-bot.yml"):
            return 200, {"id": 5, "path": ".github/workflows/run-bot.yml"}
        if "/runs" in path:
            return 200, {"workflow_runs": state["runs"]}
        if path.endswith("/dispatches"):
            return 204, {}
        raise AssertionError(path)

    monkeypatch.setattr(watchdog, "_request", fake_request)
    decision = watchdog.run_watchdog(repo="o/r", ref="main", workflow_file="run-bot.yml", token="t", bot_enabled=True, dry_run=False)
    assert decision == "dispatched"
    assert any(m == "POST" and body and body["ref"] == "main" for m, _, body in calls)

    calls.clear()
    state["runs"] = [{"id": 2, "status": "completed", "conclusion": "failure"}]
    decision = watchdog.run_watchdog(repo="o/r", ref="main", workflow_file="run-bot.yml", token="t", bot_enabled=True, dry_run=False)
    assert decision == "blocked"
    assert not any(m == "POST" for m, _, _ in calls)

    calls.clear()
    decision = watchdog.run_watchdog(repo="o/r", ref="feature", workflow_file="run-bot.yml", token="t", bot_enabled=True, dry_run=False)
    assert decision == "wrong-ref"
    assert not any(m == "POST" for m, _, _ in calls)

    calls.clear()
    assert watchdog.run_watchdog(repo="o/r", ref="main", workflow_file="run-bot.yml", token="t", bot_enabled=False, dry_run=False) == "disabled"
    assert calls == []


def test_reassemble_joins_parts_and_checks_hash(tmp_path: Path) -> None:
    source = tmp_path / "parts"
    source.mkdir()
    blob = b"hello world " * 1000
    (source / "archive.zip.001.part").write_bytes(blob[5000:])
    (source / "archive.zip.000.part").write_bytes(blob[:5000])
    target = tmp_path / "out" / "archive.zip"
    digest = hashlib.sha256(blob).hexdigest()
    path, size, actual = reassemble_mod.reassemble(source, target, sha256=digest)
    assert path == target and size == len(blob) and actual == digest
    assert target.read_bytes() == blob
    with pytest.raises(reassemble_mod.ReassembleError):
        reassemble_mod.reassemble(source, tmp_path / "x.zip", sha256="0" * 64)

    (source / "archive.zip.000.part").unlink()
    with pytest.raises(reassemble_mod.ReassembleError):
        reassemble_mod.reassemble(source, tmp_path / "y.zip")


def test_workflows_and_action_contract() -> None:
    run_bot = yaml.safe_load((ROOT / ".github/workflows/run-bot.yml").read_text(encoding="utf-8"))
    action = yaml.safe_load((ROOT / ".github/actions/bot-segment/action.yml").read_text(encoding="utf-8"))
    watchdog_yaml = yaml.safe_load((ROOT / ".github/workflows/watchdog.yml").read_text(encoding="utf-8"))
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))

    trigger = run_bot.get("on") or run_bot.get(True)
    assert list(trigger.keys()) == ["workflow_dispatch"]
    assert run_bot["permissions"] == {"contents": "write", "actions": "write"}
    assert run_bot["concurrency"] == {"group": "bale-bot-single", "cancel-in-progress": False}
    job = run_bot["jobs"]["run-bot"]
    assert "BOT_ENABLED" in job["if"] and "default_branch" in job["if"]
    assert job["timeout-minutes"] == 360
    steps = job["steps"]
    segment_steps = [s for s in steps if str(s.get("uses", "")).endswith("bot-segment")]
    assert [s["id"] for s in segment_steps] == [f"seg{i}" for i in range(1, 8)]
    assert [s["with"]["segment"] for s in segment_steps] == [str(i) for i in range(1, 8)]
    for step in segment_steps[1:]:
        assert "restore.flag" in step["if"]
    restore_step = next(s for s in steps if "restore_state.py" in str(s.get("run", "")))
    assert "--ref" in restore_step["run"] and "STATE_BOOTSTRAP" in restore_step["env"]
    dispatch_step = steps[-1]
    assert "dispatch_next.py" in dispatch_step["run"] and dispatch_step["if"].startswith("success()")
    assert any(s.get("uses", "").startswith("actions/checkout@") for s in steps)
    assert any("pip install -r requirements.txt" in str(s.get("run", "")) for s in steps)

    assert action["runs"]["using"] == "composite"
    action_steps = action["runs"]["steps"]
    run_step = action_steps[0]
    assert 'code=$?' in run_step["run"] and "42" in run_step["run"] and "restore=true" in run_step["run"]
    seal_step = next(s for s in action_steps if "state_snapshot.py" in str(s.get("run", "")))
    assert "always()" in seal_step["if"] and "restore" in seal_step["if"]
    upload_step = next(s for s in action_steps if "upload-artifact" in str(s.get("uses", "")))
    assert "always()" in upload_step["if"] and "restore" in upload_step["if"]
    assert upload_step["with"]["retention-days"] == 2
    assert "bale-state-" in upload_step["with"]["name"]

    wd_trigger = watchdog_yaml.get("on") or watchdog_yaml.get(True)
    assert "schedule" in wd_trigger and "workflow_dispatch" in wd_trigger
    assert "default_branch" in watchdog_yaml["jobs"]["watchdog"]["if"]
    assert watchdog_yaml["permissions"]["actions"] == "write"
    assert "watchdog.py" in str(watchdog_yaml["jobs"]["watchdog"]["steps"][-1]["run"])

    ci_text = json.dumps(ci)
    assert "ruff" in ci_text and "pytest" in ci_text
