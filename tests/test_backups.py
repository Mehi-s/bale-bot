from __future__ import annotations

from typing import Any

from bale_bot.backups import BackupError, BackupManager


async def test_backup_manager_creates_data_only_orphan_branch(db, make_config) -> None:
    config = make_config(backup_repository="o/r", backup_token="t")
    manager = BackupManager(db, config)
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    async def fake_api(
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        max_bytes: int = 8_000_000,
    ) -> tuple[int, Any]:
        calls.append((method, path, body))
        if method == "GET" and path.endswith("/git/ref/heads/state-backups"):
            raise BackupError("GitHub API (404): Not Found")
        if method == "POST" and path.endswith("/git/trees"):
            return 201, {"sha": "empty-tree"}
        if method == "POST" and path.endswith("/git/commits"):
            return 201, {"sha": "orphan-commit"}
        if method == "POST" and path.endswith("/git/refs"):
            return 201, {}
        raise AssertionError(f"unexpected API call: {method} {path}")

    manager._api = fake_api  # type: ignore[method-assign]
    await manager._ensure_branch()
    assert calls == [
        ("GET", "/repos/o/r/git/ref/heads/state-backups", None),
        ("POST", "/repos/o/r/git/trees", {"tree": []}),
        (
            "POST",
            "/repos/o/r/git/commits",
            {"message": "initialize data-only state backups", "tree": "empty-tree", "parents": []},
        ),
        ("POST", "/repos/o/r/git/refs", {"ref": "refs/heads/state-backups", "sha": "orphan-commit"}),
    ]
    await manager._ensure_branch()
    assert len(calls) == 4

    async def existing_api(method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        if method == "GET" and path.endswith("/git/ref/heads/state-backups"):
            return 200, {"object": {"sha": "existing"}}
        raise AssertionError(f"unexpected API call: {method} {path}")

    manager._branch_ready = False
    manager._api = existing_api  # type: ignore[method-assign]
    await manager._ensure_branch()
    assert manager._branch_ready
