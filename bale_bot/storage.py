from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from .util import iso, now_utc, tehran_day

DEFAULT_MAX_DOWNLOAD_BYTES = 1_610_612_736

SETTING_DEFAULTS: dict[str, Any] = {
    "free_search_limit": 5,
    "free_download_enabled": False,
    "free_traffic_mb": 60,
    "allowed_qualities": "240,360,480,720",
    "allow_audio": True,
    "max_upload_bytes": 19_000_000,
    "max_download_bytes": DEFAULT_MAX_DOWNLOAD_BYTES,
    "metadata_workers": 2,
    "download_workers": 2,
    "queue_max": 25,
    "active_jobs_per_user": 2,
    "hourly_jobs_limit": 30,
    "max_yt_duration": 7200,
    "max_tg_posts": 10,
    "max_tg_media": 8,
    "search_results": 8,
    "ads_enabled": True,
    "ads_frequency_per_day": 2,
    "job_timeout": 300,
    "job_attempts": 2,
    "search_cache_ttl": 300,
    "maintenance": False,
}

FEATURED_DEFAULTS = (
    ("کومان", "@kouman"),
    ("مستر بیست", "@MrBeast"),
    ("Lex Fridman", "@lexfridman"),
    ("3Blue1Brown", "@3blue1brown"),
    ("طبقه ۱۶", "@Tabaghe16"),
    ("بی پلاس", "@bpluspodcast"),
)


class StorageError(Exception):
    pass


class Database:
    def __init__(self, path: Path, *, max_state_bytes: int = 64 * 1024 * 1024) -> None:
        self.path = Path(path)
        self.max_state_bytes = max_state_bytes
        self.conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._migrate_lock = asyncio.Lock()

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path, timeout=30, isolation_level=None)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA synchronous=FULL")
        await self.conn.execute("PRAGMA foreign_keys=ON")
        await self.conn.execute("PRAGMA busy_timeout=30000")
        await self._migrate()

    async def close(self) -> None:
        if self.conn is not None:
            await self.conn.close()
            self.conn = None

    @asynccontextmanager
    async def tx(self) -> AsyncIterator[aiosqlite.Connection]:
        if self.conn is None:
            raise StorageError("database is not connected")
        async with self._lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                await self.conn.rollback()
                raise
            else:
                await self.conn.commit()

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        async with self._lock:
            if self.conn is None:
                raise StorageError("database is not connected")
            cursor = await self.conn.execute(sql, params)
            try:
                return cursor.rowcount
            finally:
                await cursor.close()

    async def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        async with self._lock:
            if self.conn is None:
                raise StorageError("database is not connected")
            cursor = await self.conn.execute(sql, params)
            try:
                row = await cursor.fetchone()
                return dict(row) if row is not None else None
            finally:
                await cursor.close()

    async def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        async with self._lock:
            if self.conn is None:
                raise StorageError("database is not connected")
            cursor = await self.conn.execute(sql, params)
            try:
                rows = await cursor.fetchall()
                return [dict(row) for row in rows]
            finally:
                await cursor.close()

    async def _migrate(self) -> None:
        assert self.conn is not None
        async with self._migrate_lock:
            folder = Path(__file__).with_name("migrations")
            files = sorted(folder.glob("*.sql"))
            await self.conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            cursor = await self.conn.execute("SELECT value FROM meta WHERE key='schema_version'")
            row = await cursor.fetchone()
            await cursor.close()
            version = int(row["value"]) if row else 0
            for file in files:
                number = int(file.stem.split("_", 1)[0])
                if number <= version:
                    continue
                script = file.read_text(encoding="utf-8")
                await self.conn.executescript(script)
                await self.conn.execute("BEGIN IMMEDIATE")
                await self.conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(number),),
                )
                await self.conn.commit()
            await self._seed()

    async def _seed(self) -> None:
        assert self.conn is not None
        await self.conn.execute("BEGIN IMMEDIATE")
        try:
            for key, value in SETTING_DEFAULTS.items():
                await self.conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                    (key, json.dumps(value, ensure_ascii=False)),
                )
            cursor = await self.conn.execute("SELECT COUNT(*) AS n FROM plans")
            row = await cursor.fetchone()
            await cursor.close()
            if row and int(row["n"]) == 0:
                await self.conn.execute(
                    "INSERT INTO plans(title, price_irr, days, traffic_mb, active, sort) "
                    "VALUES(?, ?, ?, ?, 1, 0)",
                    ("اشتراک پریمیوم ۳۰ روزه", 100_000, 30, 2000),
                )
            cursor = await self.conn.execute("SELECT COUNT(*) AS n FROM channels WHERE kind='featured'")
            row = await cursor.fetchone()
            await cursor.close()
            if row and int(row["n"]) == 0:
                await self.conn.executemany(
                    "INSERT OR IGNORE INTO channels(kind, title, ref, url, enabled, position) "
                    "VALUES('featured', ?, ?, ?, 1, ?)",
                    [
                        (title, ref, f"https://www.youtube.com/{ref}", index)
                        for index, (title, ref) in enumerate(FEATURED_DEFAULTS)
                    ],
                )
            await self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('revision', '0')")
            await self.conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema', '1')")
            await self.conn.execute("COMMIT")
        except BaseException:
            await self.conn.execute("ROLLBACK")
            raise

    async def meta_get(self, key: str) -> str | None:
        row = await self.fetchone("SELECT value FROM meta WHERE key=?", (key,))
        return str(row["value"]) if row else None

    async def meta_set(self, key: str, value: str) -> None:
        await self.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    async def bump_revision(self) -> int:
        async with self.tx() as conn:
            cursor = await conn.execute("SELECT value FROM meta WHERE key='revision'")
            row = await cursor.fetchone()
            await cursor.close()
            revision = int(row["value"]) + 1 if row else 1
            await conn.execute(
                "INSERT INTO meta(key, value) VALUES('revision', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(revision),),
            )
            return revision

    async def get_setting(self, key: str, default: Any = None) -> Any:
        row = await self.fetchone("SELECT value FROM settings WHERE key=?", (key,))
        if row is None:
            if default is not None:
                return default
            return SETTING_DEFAULTS.get(key)
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return row["value"]

    async def get_bool(self, key: str, default: bool = False) -> bool:
        value = await self.get_setting(key, default)
        return bool(value)

    async def get_int(self, key: str, default: int = 0) -> int:
        try:
            return int(await self.get_setting(key, default))
        except (TypeError, ValueError):
            return default

    async def set_setting(self, key: str, value: Any) -> None:
        if key not in SETTING_DEFAULTS:
            raise StorageError(f"unknown setting: {key}")
        await self.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    async def all_settings(self) -> dict[str, Any]:
        rows = await self.fetchall("SELECT key, value FROM settings ORDER BY key")
        return {row["key"]: json.loads(row["value"]) for row in rows}

    # --- Users and roles -------------------------------------------------
    async def ensure_user(
        self, user_id: int, username: str | None = None, first_name: str | None = None
    ) -> dict[str, Any]:
        now = iso()
        free_bytes = (await self.get_int("free_traffic_mb", 60)) * 1024**2
        async with self.tx() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO users(id, username, first_name, traffic_bytes, created_at, last_seen_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (user_id, username, first_name, free_bytes, now, now),
            )
            await conn.execute(
                "UPDATE users SET username=COALESCE(?, username), first_name=COALESCE(?, first_name), "
                "last_seen_at=? WHERE id=?",
                (username, first_name, now, user_id),
            )
            cursor = await conn.execute("SELECT * FROM users WHERE id=?", (user_id,))
            row = await cursor.fetchone()
            await cursor.close()
            assert row is not None
            return dict(row)

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        return await self.fetchone("SELECT * FROM users WHERE id=?", (user_id,))

    async def sync_owners(self, owners: frozenset[int]) -> None:
        async with self.tx() as conn:
            for owner in owners:
                await conn.execute(
                    "INSERT INTO admin_members(user_id, role, granted_by, created_at) VALUES(?, 'owner', ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET role='owner'",
                    (owner, owner, iso()),
                )
            rows = await (await conn.execute("SELECT user_id FROM admin_members WHERE role='owner'")).fetchall()
            for row in rows:
                if int(row["user_id"]) not in owners:
                    await conn.execute("DELETE FROM admin_members WHERE user_id=?", (row["user_id"],))

    # --- Opaque choices and interaction sessions ------------------------
    async def add_choice(
        self, user_id: int, chat_id: int, kind: str, payload: dict[str, Any], *, ttl: float = 3600
    ) -> str:
        choice_id = secrets.token_urlsafe(7)
        now = time.time()
        async with self.tx() as conn:
            await conn.execute("DELETE FROM choices WHERE expires_at<?", (now,))
            await conn.execute(
                "INSERT INTO choices(id, user_id, chat_id, kind, payload, expires_at) VALUES(?, ?, ?, ?, ?, ?)",
                (
                    choice_id,
                    user_id,
                    chat_id,
                    kind,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    now + ttl,
                ),
            )
        return choice_id

    async def get_choice(
        self, choice_id: str, *, user_id: int, chat_id: int, kind: str | None = None
    ) -> dict[str, Any] | None:
        if not choice_id or len(choice_id) > 32:
            return None
        row = await self.fetchone(
            "SELECT * FROM choices WHERE id=? AND user_id=? AND chat_id=? AND expires_at>=?",
            (choice_id, user_id, chat_id, time.time()),
        )
        if row is None or (kind is not None and row["kind"] != kind):
            return None
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        return {"id": row["id"], "kind": row["kind"], "payload": payload}

    async def drop_choice(self, choice_id: str) -> None:
        await self.execute("DELETE FROM choices WHERE id=?", (choice_id,))

    async def set_session(
        self,
        user_id: int,
        chat_id: int,
        action: str,
        payload: dict[str, Any] | None = None,
        *,
        ttl: float = 900,
    ) -> None:
        now = time.time()
        async with self.tx() as conn:
            await conn.execute("DELETE FROM sessions WHERE expires_at<?", (now,))
            await conn.execute(
                "INSERT INTO sessions(user_id, chat_id, action, payload, updated_at, expires_at) "
                "VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET chat_id=excluded.chat_id, "
                "action=excluded.action, payload=excluded.payload, updated_at=excluded.updated_at, "
                "expires_at=excluded.expires_at",
                (
                    user_id,
                    chat_id,
                    action,
                    json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":")),
                    now,
                    now + ttl,
                ),
            )

    async def get_session(self, user_id: int, chat_id: int) -> dict[str, Any] | None:
        row = await self.fetchone(
            "SELECT action, payload, expires_at FROM sessions WHERE user_id=? AND chat_id=?",
            (user_id, chat_id),
        )
        if row is None or float(row["expires_at"]) < time.time():
            return None
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        return {"action": str(row["action"]), "payload": payload if isinstance(payload, dict) else {}}

    async def clear_session(self, user_id: int, chat_id: int) -> None:
        await self.execute("DELETE FROM sessions WHERE user_id=? AND chat_id=?", (user_id, chat_id))

    # --- Update inbox ----------------------------------------------------
    async def store_updates(self, updates: list[dict[str, Any]]) -> None:
        if not updates:
            return
        now_offset = int(await self.meta_get("offset") or 0)
        async with self.tx() as conn:
            cursor = await conn.execute("SELECT value FROM meta WHERE key='offset'")
            row = await cursor.fetchone()
            await cursor.close()
            current = int(row["value"]) if row else 0
            next_offset = current
            for update in updates:
                update_id = update.get("update_id")
                if not isinstance(update_id, int):
                    continue
                await conn.execute(
                    "INSERT OR IGNORE INTO updates(update_id, payload, processed) VALUES(?, ?, 0)",
                    (update_id, json.dumps(update, ensure_ascii=False, separators=(",", ":"))),
                )
                next_offset = max(next_offset, update_id + 1)
            if next_offset != now_offset:
                await conn.execute(
                    "INSERT INTO meta(key, value) VALUES('offset', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(next_offset),),
                )

    async def pending_updates(self, limit: int = 50) -> list[tuple[int, dict[str, Any]]]:
        rows = await self.fetchall(
            "SELECT update_id, payload FROM updates WHERE processed=0 ORDER BY update_id LIMIT ?", (limit,)
        )
        result: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                await self.mark_processed(int(row["update_id"]))
                continue
            if isinstance(payload, dict):
                result.append((int(row["update_id"]), payload))
            else:
                await self.mark_processed(int(row["update_id"]))
        return result

    async def mark_processed(self, update_id: int) -> None:
        await self.execute("UPDATE updates SET processed=1 WHERE update_id=?", (update_id,))

    async def prune_expired(self) -> None:
        now = time.time()
        today = tehran_day()
        async with self.tx() as conn:
            await conn.execute("DELETE FROM choices WHERE expires_at<?", (now,))
            await conn.execute("DELETE FROM sessions WHERE expires_at<?", (now,))
            await conn.execute("DELETE FROM updates WHERE processed=1 AND update_id < "
                               "(SELECT COALESCE(MAX(update_id), 0) - 5000 FROM updates)")
            await conn.execute("DELETE FROM quota_events WHERE created_at < ?", (
                (now_utc().replace(day=1)).isoformat(),))
            await conn.execute("DELETE FROM ad_deliveries WHERE day < ?", (today,))

    async def audit(self, actor_id: int, action: str, target: str | None = None, **details: Any) -> None:
        await self.execute(
            "INSERT INTO audit(actor_id, action, target, details, created_at) VALUES(?, ?, ?, ?, ?)",
            (actor_id, action, target, json.dumps(details, ensure_ascii=False), iso()),
        )

    async def health(self, provider: str, ok: bool, message: str = "") -> None:
        now = iso()
        async with self.tx() as conn:
            await conn.execute(
                "INSERT INTO provider_health(provider, status, last_success_at, last_error_at, message) "
                "VALUES(?, ?, ?, ?, ?) ON CONFLICT(provider) DO UPDATE SET status=excluded.status, "
                "last_success_at=CASE WHEN excluded.status='ok' THEN excluded.last_success_at ELSE provider_health.last_success_at END, "
                "last_error_at=CASE WHEN excluded.status!='ok' THEN excluded.last_error_at ELSE provider_health.last_error_at END, "
                "message=excluded.message",
                (provider, "ok" if ok else "error", now if ok else None, None if ok else now, message[:500]),
            )
