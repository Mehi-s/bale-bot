"""Consistent, compressed, encrypted SQLite snapshots shared by runtime and scripts."""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import tempfile
import zlib
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

MAGIC = b"SQLite format 3\x00"
ENVELOPE_VERSION = 1


class SnapshotError(Exception):
    pass


def _normalize_keys(keys: list[str] | tuple[str, ...]) -> list[bytes]:
    result = []
    for key in keys:
        if key:
            result.append(str(key).strip().encode("ascii"))
    return result


def encrypt_database_file(db_path: Path, key: str, *, max_bytes: int) -> tuple[bytes, dict[str, Any]]:
    """Copy a live SQLite DB with the backup API, compress and encrypt it."""
    if not db_path.is_file():
        raise SnapshotError("database file does not exist")
    key_bytes = _normalize_keys([key])[0]
    with tempfile.TemporaryDirectory(prefix="snapshot-") as tmp:
        plain_path = Path(tmp) / "state.db"
        src = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=30)
        dst = sqlite3.connect(plain_path)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()
        plain = plain_path.read_bytes()
    if not plain.startswith(MAGIC):
        raise SnapshotError("database snapshot is not a SQLite file")
    if len(plain) > max_bytes:
        raise SnapshotError(f"state is larger than allowed limit ({len(plain)} > {max_bytes})")
    compressed = zlib.compress(plain, 6)
    digest = hashlib.sha256(plain).hexdigest()
    cipher = Fernet(key_bytes).encrypt(compressed)
    from .util import iso

    envelope = {
        "version": ENVELOPE_VERSION,
        "cipher": "fernet+zlib+sqlite-backup",
        "created_at": iso(),
        "plain_size": len(plain),
        "compressed_size": len(compressed),
        "sha256": digest,
        "payload": base64.b64encode(cipher).decode("ascii"),
    }
    encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return encoded, envelope


def decrypt_snapshot(data: bytes, keys: list[str], *, max_bytes: int) -> tuple[dict[str, Any], bytes]:
    """Verify and decrypt a snapshot envelope. Tries keys in order (current, previous)."""
    if len(data) > max_bytes * 2 + 1_000_000:
        raise SnapshotError("snapshot file is larger than allowed limit")
    try:
        envelope = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SnapshotError("snapshot is not a valid envelope") from exc
    if not isinstance(envelope, dict) or envelope.get("version") != ENVELOPE_VERSION:
        raise SnapshotError("unsupported snapshot version")
    if envelope.get("cipher") != "fernet+zlib+sqlite-backup":
        raise SnapshotError("unsupported snapshot cipher")
    try:
        cipher = base64.b64decode(str(envelope.get("payload") or ""), validate=True)
    except (ValueError, TypeError) as exc:
        raise SnapshotError("snapshot payload is malformed") from exc
    plain: bytes | None = None
    last_error: Exception | None = None
    for key in _normalize_keys(keys):
        try:
            compressed = Fernet(key).decrypt(cipher)
            plain = zlib.decompress(compressed)
            break
        except (InvalidToken, ValueError, zlib.error) as exc:
            last_error = exc
            continue
    if plain is None:
        raise SnapshotError("snapshot could not be decrypted with configured keys") from last_error
    if len(plain) > max_bytes:
        raise SnapshotError("decrypted state is larger than allowed limit")
    digest = hashlib.sha256(plain).hexdigest()
    if digest != envelope.get("sha256"):
        raise SnapshotError("snapshot integrity check failed")
    if int(envelope.get("plain_size") or -1) != len(plain):
        raise SnapshotError("snapshot size metadata mismatch")
    if not plain.startswith(MAGIC):
        raise SnapshotError("decrypted payload is not a SQLite database")
    return envelope, plain


def verify_sqlite_bytes(plain: bytes, *, required_tables: tuple[str, ...] = ("meta", "users", "jobs", "orders", "settings")) -> None:
    if not plain.startswith(MAGIC):
        raise SnapshotError("not a SQLite database")
    with tempfile.TemporaryDirectory(prefix="verify-") as tmp:
        path = Path(tmp) / "state.db"
        path.write_bytes(plain)
        conn = sqlite3.connect(path)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            if not row or str(row[0]).lower() != "ok":
                raise SnapshotError(f"SQLite integrity check failed: {row[0] if row else 'unknown'}")
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = [name for name in required_tables if name not in tables]
            if missing:
                raise SnapshotError(f"snapshot is missing required tables: {', '.join(missing)}")
        except sqlite3.DatabaseError as exc:
            raise SnapshotError(f"SQLite verification failed: {exc}") from exc
        finally:
            conn.close()
