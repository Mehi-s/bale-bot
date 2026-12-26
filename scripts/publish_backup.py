from __future__ import annotations

import argparse
import asyncio
import base64
import os
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bale_bot.config import ConfigError, validate_fernet_key  # noqa: E402
from bale_bot.snapshot import SnapshotError, encrypt_database_file  # noqa: E402

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
MAX_KEEP = 10
PRUNE_THRESHOLD = 14


class PublishError(Exception):
    pass


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "bale-bot-backup-publish",
    }


def snapshot_name(revision: int = 0) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-r{int(revision)}-{secrets.token_hex(3)}.snap.enc"


async def _api(
    session: aiohttp.ClientSession,
    method: str,
    path: str,
    token: str,
    *,
    body: dict[str, Any] | None = None,
    allow_404: bool = False,
) -> Any:
    async with session.request(
        method,
        f"{API_ROOT}{path}",
        headers=_headers(token),
        json=body,
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=40),
    ) as response:
        status = int(response.status)
        text = await response.text(errors="replace")
        if allow_404 and status == 404:
            return None
        if not 200 <= status < 300:
            raise PublishError(f"GitHub API {method} {path} failed with HTTP {status}: {text[:200]}")
        if not text.strip():
            return {}
        import json

        try:
            return json.loads(text)
        except ValueError:
            return {}


async def ensure_branch(session: aiohttp.ClientSession, repo: str, token: str, branch: str) -> None:
    encoded = quote(branch, safe="")
    existing = await _api(session, "GET", f"/repos/{repo}/git/ref/heads/{encoded}", token, allow_404=True)
    if isinstance(existing, dict) and existing.get("object", {}).get("sha"):
        return
    tree = await _api(session, "POST", f"/repos/{repo}/git/trees", token, body={"tree": []})
    tree_sha = str(tree.get("sha") or "") if isinstance(tree, dict) else ""
    if not tree_sha:
        raise PublishError("could not create empty tree for backups branch")
    commit = await _api(
        session,
        "POST",
        f"/repos/{repo}/git/commits",
        token,
        body={"message": "initialize data-only state backups", "tree": tree_sha, "parents": []},
    )
    commit_sha = str(commit.get("sha") or "") if isinstance(commit, dict) else ""
    if not commit_sha:
        raise PublishError("could not create initial backups commit")
    await _api(
        session,
        "POST",
        f"/repos/{repo}/git/refs",
        token,
        body={"ref": f"refs/heads/{branch}", "sha": commit_sha},
    )


async def publish_snapshot(
    session: aiohttp.ClientSession, *, repo: str, token: str, branch: str, name: str, data: bytes, message: str
) -> None:
    await ensure_branch(session, repo, token, branch)
    await _api(
        session,
        "PUT",
        f"/repos/{repo}/contents/snapshots/{quote(name, safe='')}",
        token,
        body={
            "message": message,
            "content": base64.b64encode(data).decode("ascii"),
            "branch": branch,
        },
    )


async def prune_snapshots(session: aiohttp.ClientSession, *, repo: str, token: str, branch: str) -> int:
    listing = await _api(
        session, "GET", f"/repos/{repo}/contents/snapshots?ref={quote(branch, safe='')}", token, allow_404=True
    )
    if not isinstance(listing, list):
        return 0
    items = [
        {"name": str(item.get("name") or ""), "sha": str(item.get("sha") or "")}
        for item in listing
        if isinstance(item, dict) and item.get("type") == "file" and str(item.get("name") or "").endswith(".snap.enc")
    ]
    items.sort(key=lambda item: item["name"], reverse=True)
    if len(items) < PRUNE_THRESHOLD:
        return 0
    removed = 0
    for item in items[MAX_KEEP:]:
        await _api(
            session,
            "DELETE",
            f"/repos/{repo}/contents/snapshots/{quote(item['name'], safe='')}",
            token,
            body={
                "message": f"prune old state snapshot {item['name']}",
                "sha": item["sha"],
                "branch": branch,
            },
        )
        removed += 1
    return removed


async def publish_from_database(
    *,
    db_path: Path,
    key: str,
    repo: str,
    token: str,
    branch: str,
    max_bytes: int = 64 * 1024 * 1024,
    prune: bool = True,
    session: aiohttp.ClientSession | None = None,
) -> dict[str, Any]:
    validate_fernet_key(key)
    data, envelope = encrypt_database_file(db_path, key, max_bytes=max_bytes)
    name = snapshot_name(0)
    own_session = session is None
    if session is None:
        session = aiohttp.ClientSession(
            trust_env=False,
            connector=aiohttp.TCPConnector(limit=5),
            timeout=aiohttp.ClientTimeout(total=None, connect=20, sock_connect=20, sock_read=60),
        )
    try:
        await publish_snapshot(
            session, repo=repo, token=token, branch=branch, name=name, data=data, message=f"state snapshot {name}"
        )
        removed = await prune_snapshots(session, repo=repo, token=token, branch=branch) if prune else 0
    finally:
        if own_session:
            await session.close()
    return {"name": name, "size": len(data), "created_at": envelope.get("created_at"), "pruned": removed}


async def _run(args: argparse.Namespace) -> int:
    key = os.environ.get("STATE_ENCRYPTION_KEY", "").strip()
    if not key:
        print("error: STATE_ENCRYPTION_KEY is not configured", file=sys.stderr)
        return 2
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = (args.repo or os.environ.get("GITHUB_REPOSITORY", "")).strip()
    if not token or not repo:
        print("error: GITHUB_TOKEN or repository is missing", file=sys.stderr)
        return 2
    try:
        info = await publish_from_database(
            db_path=Path(args.db),
            key=key,
            repo=repo,
            token=token,
            branch=args.branch,
            max_bytes=args.max_bytes,
            prune=not args.no_prune,
        )
    except (PublishError, ConfigError, SnapshotError, aiohttp.ClientError, TimeoutError, OSError, ValueError) as exc:
        print(f"backup publish failed: {exc}", file=sys.stderr)
        return 1
    print(f"published encrypted snapshot {info['name']} ({info['size']} bytes, pruned {info['pruned']})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish an encrypted state snapshot to the backup branch via GitHub API")
    parser.add_argument("--db", default=os.environ.get("STATE_DB", "data/state.db"))
    parser.add_argument("--repo", default=None)
    parser.add_argument("--branch", default=os.environ.get("STATE_BACKUP_BRANCH", "state-backups"))
    parser.add_argument("--max-bytes", type=int, default=int(os.environ.get("STATE_MAX_BYTES", str(64 * 1024 * 1024))))
    parser.add_argument("--no-prune", action="store_true")
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
