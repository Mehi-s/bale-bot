from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .config import Config
from .http import FetchError, SafeFetcher
from .snapshot import SnapshotError, decrypt_snapshot, encrypt_database_file, verify_sqlite_bytes
from .storage import Database
from .util import iso

log = logging.getLogger("bale_bot.backups")
GITHUB_API = "https://api.github.com"
SNAP_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,110}\.snap\.enc$")
MAX_KEEP = 10
PRUNE_THRESHOLD = 14


class BackupError(Exception):
    pass


class BackupManager:
    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config
        self._lock = asyncio.Lock()
        self._branch_ready = False
        self._fetcher: SafeFetcher | None = None
        self.restore_requested = False
        self.last_error: str | None = None
        self.last_success_at: str | None = None

    @property
    def configured(self) -> bool:
        return self.config.backups_configured

    async def close(self) -> None:
        if self._fetcher is not None:
            await self._fetcher.close()
            self._fetcher = None

    async def _get_fetcher(self) -> SafeFetcher:
        if self._fetcher is None:
            self._fetcher = SafeFetcher(timeout=40)
            await self._fetcher.__aenter__()
        return self._fetcher

    async def _api(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        max_bytes: int = 8_000_000,
    ) -> tuple[int, Any]:
        if not self.config.backups_configured:
            raise BackupError("پشتیبان‌گیری مخزن پیکربندی نشده است.")
        fetcher = await self._get_fetcher()
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bale-hub-bot",
            "Authorization": f"Bearer {self.config.backup_token}",
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        try:
            _, status, _, raw = await fetcher.fetch_bytes(
                GITHUB_API + path, method=method, headers=headers, data=data, max_bytes=max_bytes
            )
        except FetchError as exc:
            raise BackupError(f"ارتباط با گیت‌هاب برقرار نشد: {exc.message}") from exc
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                parsed = None
        if status >= 400:
            message = ""
            if isinstance(parsed, dict):
                message = str(parsed.get("message") or "")
            raise BackupError(f"GitHub API ({status}): {message[:200]}")
        return status, parsed

    async def _ensure_branch(self) -> None:
        if self._branch_ready:
            return
        repo = self.config.backup_repository
        branch = self.config.backup_branch
        assert repo is not None
        try:
            await self._api("GET", f"/repos/{repo}/git/ref/heads/{quote(branch, safe='')}")
            self._branch_ready = True
            return
        except BackupError as exc:
            if "404" not in str(exc):
                raise
        _, tree = await self._api("POST", f"/repos/{repo}/git/trees", body={"tree": []})
        tree_sha = str(tree.get("sha") or "") if isinstance(tree, dict) else ""
        if not tree_sha:
            raise BackupError("ساخت شاخه خالی پشتیبان ناموفق بود.")
        _, commit = await self._api(
            "POST",
            f"/repos/{repo}/git/commits",
            body={"message": "initialize data-only state backups", "tree": tree_sha, "parents": []},
        )
        commit_sha = str(commit.get("sha") or "") if isinstance(commit, dict) else ""
        if not commit_sha:
            raise BackupError("ساخت Commit اولیه شاخه پشتیبان ناموفق بود.")
        try:
            await self._api(
                "POST",
                f"/repos/{repo}/git/refs",
                body={"ref": f"refs/heads/{branch}", "sha": commit_sha},
            )
        except BackupError as exc:
            if "422" not in str(exc) and "Reference already exists" not in str(exc):
                raise
        self._branch_ready = True

    def _snapshot_name(self, revision: int, suffix: str = "") -> str:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        return f"{stamp}-r{revision}-{secrets.token_hex(3)}{suffix}.snap.enc"

    async def _publish(self, name: str, data: bytes, message: str) -> None:
        await self._ensure_branch()
        repo = self.config.backup_repository
        assert repo is not None
        await self._api(
            "PUT",
            f"/repos/{repo}/contents/snapshots/{quote(name)}",
            body={
                "message": message,
                "content": base64.b64encode(data).decode("ascii"),
                "branch": self.config.backup_branch,
            },
            max_bytes=2_000_000,
        )

    async def list_snapshots(self, limit: int = 12) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        repo = self.config.backup_repository
        try:
            _, listing = await self._api(
                "GET", f"/repos/{repo}/contents/snapshots?ref={quote(self.config.backup_branch, safe='')}"
            )
        except BackupError as exc:
            if "404" in str(exc):
                return []
            raise
        items: list[dict[str, Any]] = []
        if isinstance(listing, list):
            for item in listing:
                if not isinstance(item, dict) or item.get("type") != "file":
                    continue
                name = str(item.get("name") or "")
                if SNAP_NAME_RE.match(name):
                    items.append({"name": name, "size": int(item.get("size") or 0), "sha": str(item.get("sha") or "")})
        items.sort(key=lambda item: item["name"], reverse=True)
        return items[:limit]

    async def fetch_snapshot(self, name: str) -> bytes:
        if not SNAP_NAME_RE.match(name):
            raise BackupError("نام فایل پشتیبان معتبر نیست.")
        repo = self.config.backup_repository
        ref = quote(self.config.backup_branch, safe="")
        _, meta = await self._api("GET", f"/repos/{repo}/contents/snapshots/{quote(name)}?ref={ref}")
        sha = str(meta.get("sha") or "") if isinstance(meta, dict) else ""
        if not sha:
            raise BackupError("شناسه فایل پشتیبان پیدا نشد.")
        _, blob = await self._api(
            "GET",
            f"/repos/{repo}/git/blobs/{sha}",
            max_bytes=self.config.max_state_bytes * 2 + 2_000_000,
        )
        if not isinstance(blob, dict) or blob.get("encoding") != "base64":
            raise BackupError("محتوای فایل پشتیبان قابل خواندن نبود.")
        try:
            return base64.b64decode(str(blob.get("content") or ""), validate=False)
        except (ValueError, TypeError) as exc:
            raise BackupError("فایل پشتیبان خراب است.") from exc

    async def _prune(self) -> None:
        snapshots = await self.list_snapshots(limit=50)
        if len(snapshots) < PRUNE_THRESHOLD:
            return
        repo = self.config.backup_repository
        for item in snapshots[MAX_KEEP:]:
            try:
                await self._api(
                    "DELETE",
                    f"/repos/{repo}/contents/snapshots/{quote(item['name'])}",
                    body={
                        "message": f"prune old state snapshot {item['name']}",
                        "sha": item["sha"],
                        "branch": self.config.backup_branch,
                    },
                )
            except BackupError as exc:
                log.warning("snapshot prune failed for %s: %s", item["name"], exc)
                break

    async def backup_now(self, *, reason: str = "periodic") -> dict[str, Any]:
        if not self.configured:
            raise BackupError("پشتیبان‌گیری مخزن پیکربندی نشده است.")
        async with self._lock:
            revision = int(await self.db.meta_get("revision") or 0)
            name = self._snapshot_name(revision)
            folder = self.config.temp_root / "backups"
            folder.mkdir(parents=True, exist_ok=True)
            tmp_path = folder / (name + ".tmp")
            created = iso()
            try:
                data, envelope = await asyncio.to_thread(
                    encrypt_database_file, self.db.path, self.config.state_key, max_bytes=self.config.max_state_bytes
                )
                tmp_path.write_bytes(data)
                await self._publish(
                    name,
                    data,
                    f"state snapshot r{revision} ({reason})",
                )
                try:
                    await self._prune()
                except BackupError as exc:
                    log.warning("snapshot prune list failed: %s", exc)
                await self.db.execute(
                    "INSERT INTO backup_history(name, created_at, size, revision, status, error) "
                    "VALUES(?, ?, ?, ?, 'ok', NULL) ON CONFLICT(name) DO UPDATE SET "
                    "size=excluded.size, revision=excluded.revision, status='ok', error=NULL",
                    (name, envelope["created_at"], len(data), revision),
                )
                await self.db.meta_set("last_backup_at", created)
                await self.db.meta_set("last_backup_name", name)
                self.last_error = None
                self.last_success_at = created
                return {"name": name, "size": len(data), "revision": revision, "created_at": envelope["created_at"]}
            except (BackupError, SnapshotError, OSError) as exc:
                self.last_error = str(exc)
                try:
                    await self.db.execute(
                        "INSERT INTO backup_history(name, created_at, size, revision, status, error) "
                        "VALUES(?, ?, 0, ?, 'error', ?) ON CONFLICT(name) DO UPDATE SET status='error', error=excluded.error",
                        (name, created, revision, str(exc)[:300]),
                    )
                except Exception:  # pragma: no cover
                    pass
                raise BackupError(f"ثبت پشتیبان ناموفق بود: {exc}") from exc
            finally:
                tmp_path.unlink(missing_ok=True)

    async def critical_checkpoint(self, *, timeout: float = 8.0) -> bool:
        """Checkpoint financial state before accepting checkout. Fail-closed when backups are configured."""
        if not self.configured:
            return True
        try:
            await asyncio.wait_for(self.backup_now(reason="critical"), timeout=timeout)
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            log.error("critical checkpoint failed: %s", exc)
            return False

    async def periodic_loop(self, stop_event: asyncio.Event) -> None:
        if not self.configured:
            return
        interval = max(30, self.config.backup_interval)
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                break
            except TimeoutError:
                pass
            try:
                info = await self.backup_now(reason="periodic")
                log.info("periodic backup published: %s (%s bytes)", info["name"], info["size"])
            except Exception as exc:  # noqa: BLE001
                log.error("periodic backup failed: %s", exc)

    async def restore_snapshot(self, name: str) -> dict[str, Any]:
        """Verify a chosen snapshot, republish it as the newest generation, and request a clean process restart.

        The hosting workflow must skip snapshotting the current process state when the restore flag
        exists and start a fresh run, which restores the newest repository snapshot.
        """
        if not self.configured:
            raise BackupError("پشتیبان‌گیری مخزن پیکربندی نشده است.")
        if not SNAP_NAME_RE.match(name):
            raise BackupError("نام فایل پشتیبان معتبر نیست.")
        async with self._lock:
            data = await self.fetch_snapshot(name)
            keys = [self.config.state_key] + ([self.config.state_key_previous] if self.config.state_key_previous else [])
            try:
                envelope, plain = await asyncio.to_thread(
                    decrypt_snapshot, data, keys, max_bytes=self.config.max_state_bytes
                )
                await asyncio.to_thread(verify_sqlite_bytes, plain)
            except SnapshotError as exc:
                raise BackupError(f"فایل پشتیبان تأیید نشد: {exc}") from exc
            revision = int(envelope.get("revision") or 0)
            if revision == 0:
                for row in (await _meta_from_plain(plain)):
                    if row[0] == "revision":
                        try:
                            revision = int(row[1])
                        except (TypeError, ValueError):
                            revision = 0
            new_name = self._snapshot_name(revision, suffix="-restored")
            await self._publish(new_name, data, f"restore requested from {name}")
            flag = self.config.restore_flag_path
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text(json.dumps({"snapshot": new_name, "source": name, "requested_at": iso()}), encoding="utf-8")
            await self.db.execute(
                "INSERT INTO backup_history(name, created_at, size, revision, status, error, restored_from) "
                "VALUES(?, ?, ?, ?, 'restored', NULL, ?) "
                "ON CONFLICT(name) DO UPDATE SET status='restored', restored_from=excluded.restored_from",
                (new_name, iso(), len(data), revision, name),
            )
            await self.db.audit(0, "backup.restore_publish", new_name, source=name)
            self.restore_requested = True
            return {"new_name": new_name, "source": name, "flag": str(flag)}

    async def history(self, limit: int = 8) -> list[dict[str, Any]]:
        return await self.db.fetchall(
            "SELECT * FROM backup_history ORDER BY created_at DESC, name DESC LIMIT ?", (limit,)
        )


async def _meta_from_plain(plain: bytes) -> list[tuple[str, str]]:
    import sqlite3
    import tempfile

    with tempfile.TemporaryDirectory(prefix="meta-") as tmp:
        path = Path(tmp) / "state.db"
        path.write_bytes(plain)
        conn = sqlite3.connect(path)
        try:
            return [(str(a), str(b)) for a, b in conn.execute("SELECT key, value FROM meta WHERE key='revision'")]
        except sqlite3.DatabaseError:
            return []
        finally:
            conn.close()
