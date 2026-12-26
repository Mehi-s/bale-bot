from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bale_bot.config import ConfigError, validate_fernet_key  # noqa: E402
from bale_bot.snapshot import SnapshotError, encrypt_database_file  # noqa: E402


def snapshot_bytes(db_path: Path, key: str, *, max_bytes: int = 64 * 1024 * 1024) -> bytes:
    data, _envelope = encrypt_database_file(db_path, key, max_bytes=max_bytes)
    return data


def write_snapshot(db_path: Path, output_path: Path, key: str, *, max_bytes: int = 64 * 1024 * 1024) -> int:
    validate_fernet_key(key)
    encrypted = snapshot_bytes(db_path, key, max_bytes=max_bytes)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".snapshot-", dir=output_path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as sink:
            sink.write(encrypted)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, output_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return len(encrypted)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build an encrypted checkpoint of the bot SQLite state")
    parser.add_argument("--db", default=os.environ.get("STATE_DB", "data/state.db"))
    parser.add_argument("--output", default="checkpoint/state.db.enc")
    parser.add_argument("--max-bytes", type=int, default=int(os.environ.get("STATE_MAX_BYTES", str(64 * 1024 * 1024))))
    args = parser.parse_args(argv)
    key = os.environ.get("STATE_ENCRYPTION_KEY", "").strip()
    if not key:
        print("error: STATE_ENCRYPTION_KEY is not configured", file=sys.stderr)
        return 2
    try:
        size = write_snapshot(Path(args.db), Path(args.output), key, max_bytes=args.max_bytes)
    except (ConfigError, SnapshotError, OSError, ValueError) as exc:
        print(f"snapshot failed: {exc}", file=sys.stderr)
        return 1
    print(f"encrypted checkpoint written: {args.output} ({size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
