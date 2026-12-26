from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
import re
import stat
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bale_bot.config import ConfigError, validate_fernet_key  # noqa: E402
from bale_bot.snapshot import SnapshotError, decrypt_snapshot, verify_sqlite_bytes  # noqa: E402

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
SNAP_RE = re.compile(r"^[A-Za-z0-9._-]{1,110}\.snap\.enc$")
ARTIFACT_PREFIX = "bale-state-"
MAX_ARTIFACT_BYTES = 96 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 80 * 1024 * 1024


class RestoreError(Exception):
    pass


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "bale-bot-state-restore",
    }


async def _get_json(session: aiohttp.ClientSession, url: str, token: str, *, allow_404: bool = False) -> Any:
    async with session.get(
        url, headers=_headers(token), allow_redirects=False, timeout=aiohttp.ClientTimeout(total=40)
    ) as response:
        status = int(response.status)
        if allow_404 and status == 404:
            return None
        if status != 200:
            raise RestoreError(f"GitHub API request failed with HTTP {status}: {url.split('?')[0]}")
        try:
            return json.loads(await response.text(errors="replace"))
        except ValueError as exc:
            raise RestoreError("GitHub returned invalid JSON") from exc


async def fetch_default_branch(session: aiohttp.ClientSession, repo: str, token: str) -> str:
    data = await _get_json(session, f"{API_ROOT}/repos/{repo}", token)
    if not isinstance(data, dict):
        raise RestoreError("repository metadata is invalid")
    full_name = str(data.get("full_name") or "")
    if full_name and full_name.lower() != repo.lower():
        raise RestoreError("repository identity does not match configuration")
    branch = data.get("default_branch")
    if not isinstance(branch, str) or not branch:
        raise RestoreError("could not resolve repository default branch")
    return branch


async def list_repo_snapshots(
    session: aiohttp.ClientSession, repo: str, token: str, branch: str, limit: int = 8
) -> list[dict[str, Any]]:
    listing = await _get_json(
        session,
        f"{API_ROOT}/repos/{repo}/contents/snapshots?ref={quote(branch, safe='')}",
        token,
        allow_404=True,
    )
    if not isinstance(listing, list):
        return []
    items = []
    for item in listing:
        if not isinstance(item, dict) or item.get("type") != "file":
            continue
        name = str(item.get("name") or "")
        if SNAP_RE.match(name) and isinstance(item.get("sha"), str):
            items.append({"name": name, "sha": item["sha"], "size": int(item.get("size") or 0)})
    items.sort(key=lambda entry: entry["name"], reverse=True)
    return items[:limit]


async def fetch_blob(session: aiohttp.ClientSession, repo: str, token: str, sha: str) -> bytes:
    blob = await _get_json(session, f"{API_ROOT}/repos/{repo}/git/blobs/{sha}", token)
    if not isinstance(blob, dict) or blob.get("encoding") != "base64":
        raise RestoreError("snapshot blob is not base64 encoded")
    try:
        return base64.b64decode(str(blob.get("content") or ""), validate=False)
    except ValueError as exc:
        raise RestoreError("snapshot blob is corrupt") from exc


def decode_and_verify(data: bytes, keys: list[str], max_bytes: int) -> tuple[dict[str, Any], bytes]:
    if not data or len(data) > MAX_SNAPSHOT_BYTES or len(data) > max_bytes * 2:
        raise RestoreError("snapshot size is out of bounds")
    last: Exception | None = None
    for key in keys:
        try:
            envelope, plain = decrypt_snapshot(data, [key], max_bytes=max_bytes)
            verify_sqlite_bytes(plain)
            return envelope, plain
        except (SnapshotError, ValueError) as exc:
            last = exc
    raise RestoreError(f"snapshot failed authentication or integrity verification: {last}")


async def restore_from_repo(
    session: aiohttp.ClientSession,
    *,
    repo: str,
    token: str,
    branch: str,
    keys: list[str],
    max_bytes: int,
) -> tuple[str, bytes, dict[str, Any]] | None:
    snapshots = await list_repo_snapshots(session, repo, token, branch)
    if not snapshots:
        return None
    errors: list[str] = []
    for item in snapshots:
        try:
            data = await fetch_blob(session, repo, token, item["sha"])
            envelope, plain = decode_and_verify(data, keys, max_bytes)
            return item["name"], plain, envelope
        except (RestoreError, aiohttp.ClientError, TimeoutError, OSError) as exc:
            errors.append(f"{item['name']}: {exc}")
    raise RestoreError("no valid encrypted snapshot found on backup branch; " + "; ".join(errors[-3:]))


def _trusted_run(run: dict[str, Any], repo: str, branch: str, workflow_file: str) -> bool:
    if run.get("event") != "workflow_dispatch" or run.get("head_branch") != branch:
        return False
    for field in ("repository", "head_repository"):
        info = run.get(field) if isinstance(run.get(field), dict) else {}
        name = str(info.get("full_name") or "")
        if name and name.lower() != repo.lower():
            return False
    path = str(run.get("path") or "")
    if path and path != f".github/workflows/{workflow_file}":
        return False
    return isinstance(run.get("id"), int)


def extract_artifact_checkpoint(zip_bytes: bytes) -> bytes:
    if len(zip_bytes) > MAX_ARTIFACT_BYTES:
        raise RestoreError("artifact zip is too large")
    try:
        bundle = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except (zipfile.BadZipFile, ValueError) as exc:
        raise RestoreError("artifact is not a valid zip file") from exc
    with bundle:
        infos = bundle.infolist()
        files = [entry for entry in infos if not entry.is_dir()]
        if len(files) != 1:
            raise RestoreError("artifact must contain exactly one checkpoint file")
        info = files[0]
        name = info.filename
        if not name or "\\" in name or "\x00" in name or name.startswith("/"):
            raise RestoreError("artifact entry name is invalid")
        path = PurePosixPath(name)
        if any(part in {"", ".", ".."} for part in path.parts):
            raise RestoreError("artifact entry path is invalid")
        if path.name != "state.db.enc" or len(path.parts) > 2 or (len(path.parts) == 2 and path.parts[0] != "checkpoint"):
            raise RestoreError("artifact does not contain checkpoint/state.db.enc")
        if stat.S_ISLNK(info.external_attr >> 16) or info.file_size > MAX_ARTIFACT_BYTES:
            raise RestoreError("artifact entry is unsafe")
        try:
            data = bundle.read(info)
        except (zipfile.BadZipFile, RuntimeError, OSError, ValueError) as exc:
            raise RestoreError("could not read artifact checkpoint") from exc
        if not data or len(data) > MAX_ARTIFACT_BYTES:
            raise RestoreError("artifact checkpoint size is invalid")
        return data


async def download_artifact_zip(session: aiohttp.ClientSession, repo: str, token: str, artifact_id: int) -> bytes:
    url = f"{API_ROOT}/repos/{repo}/actions/artifacts/{artifact_id}/zip"
    headers = _headers(token)
    for _ in range(4):
        async with session.get(
            url, headers=headers, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=120)
        ) as response:
            status = int(response.status)
            if status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if not location or not location.startswith("https://"):
                    raise RestoreError("artifact redirect target is invalid")
                url = location
                headers = {"User-Agent": "bale-bot-state-restore"}
                continue
            if status != 200:
                raise RestoreError(f"artifact download failed with HTTP {status}")
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > MAX_ARTIFACT_BYTES:
                raise RestoreError("artifact zip is too large")
            data = await response.content.read(MAX_ARTIFACT_BYTES + 1)
            if len(data) > MAX_ARTIFACT_BYTES:
                raise RestoreError("artifact zip is too large")
            return data
    raise RestoreError("too many artifact download redirects")


async def restore_from_artifacts(
    session: aiohttp.ClientSession,
    *,
    repo: str,
    token: str,
    branch: str,
    keys: list[str],
    max_bytes: int,
    workflow_file: str,
) -> tuple[str, bytes, dict[str, Any]] | None:
    workflow = await _get_json(
        session, f"{API_ROOT}/repos/{repo}/actions/workflows/{quote(workflow_file)}", token, allow_404=True
    )
    if not isinstance(workflow, dict) or not isinstance(workflow.get("id"), int):
        return None
    if workflow.get("path") != f".github/workflows/{workflow_file}":
        return None
    workflow_id = int(workflow["id"])
    runs_data = await _get_json(
        session,
        f"{API_ROOT}/repos/{repo}/actions/workflows/{workflow_id}/runs"
        f"?branch={quote(branch, safe='')}&event=workflow_dispatch&status=completed&per_page=20",
        token,
    )
    runs = runs_data.get("workflow_runs") if isinstance(runs_data, dict) else None
    if not isinstance(runs, list):
        return None
    candidates: list[dict[str, Any]] = []
    for run in runs:
        if not isinstance(run, dict) or not _trusted_run(run, repo, branch, workflow_file):
            continue
        run_id = int(run["id"])
        data = await _get_json(session, f"{API_ROOT}/repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100", token)
        artifacts = data.get("artifacts") if isinstance(data, dict) else None
        if not isinstance(artifacts, list):
            continue
        for artifact in artifacts:
            if not isinstance(artifact, dict) or artifact.get("expired") is True:
                continue
            name = artifact.get("name")
            if not isinstance(name, str) or not name.startswith(ARTIFACT_PREFIX) or not isinstance(artifact.get("id"), int):
                continue
            candidates.append(
                {"id": int(artifact["id"]), "name": name, "created_at": str(artifact.get("created_at") or "")}
            )
    candidates.sort(key=lambda item: (item["created_at"], item["id"]), reverse=True)
    errors: list[str] = []
    for item in candidates[:5]:
        try:
            zip_bytes = await download_artifact_zip(session, repo, token, item["id"])
            encrypted = extract_artifact_checkpoint(zip_bytes)
            envelope, plain = decode_and_verify(encrypted, keys, max_bytes)
            return item["name"], plain, envelope
        except (RestoreError, SnapshotError, aiohttp.ClientError, TimeoutError, OSError) as exc:
            errors.append(f"{item['name']}: {exc}")
    if errors:
        print("warning: artifact recovery candidates were invalid: " + "; ".join(errors[-2:]), file=sys.stderr)
    return None


def write_database(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm", "-journal"):
        Path(str(dest) + suffix).unlink(missing_ok=True)
    if dest.exists():
        os.replace(dest, Path(str(dest) + ".prev"))
    handle, temp_name = tempfile.mkstemp(prefix=".restore-", dir=dest.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as sink:
            sink.write(data)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, dest)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


async def restore(
    session: aiohttp.ClientSession,
    *,
    repo: str,
    token: str,
    keys: list[str],
    ref: str | None,
    dest: Path,
    workflow_file: str = "run-bot.yml",
    branch: str = "state-backups",
    bootstrap: bool = False,
) -> str:
    branch_default = await fetch_default_branch(session, repo, token)
    if ref is not None and ref != branch_default:
        raise RestoreError(f"restore is only allowed on default branch '{branch_default}', got '{ref}'")
    max_bytes = int(os.environ.get("STATE_MAX_BYTES", str(64 * 1024 * 1024)))
    result = await restore_from_repo(session, repo=repo, token=token, branch=branch, keys=keys, max_bytes=max_bytes)
    source: tuple[str, bytes, dict[str, Any]] | None = result
    if source is None:
        source = await restore_from_artifacts(
            session,
            repo=repo,
            token=token,
            branch=branch_default,
            keys=keys,
            max_bytes=max_bytes,
            workflow_file=workflow_file,
        )
    if source is None:
        if not bootstrap:
            raise RestoreError(
                "no encrypted backup was found. If this is a genuinely fresh repository, set STATE_BOOTSTRAP=fresh "
                "for the first run only; otherwise backups must be restored (refusing to start empty)."
            )
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(dest) + suffix).unlink(missing_ok=True)
        if dest.exists():
            os.replace(dest, Path(str(dest) + ".prev"))
        return "fresh"
    name, plain, envelope = source
    write_database(dest, plain)
    return f"restored:{name}:{envelope.get('sha256', '')[:12]}"


async def _run(args: argparse.Namespace) -> int:
    key = os.environ.get("STATE_ENCRYPTION_KEY", "").strip()
    if not key:
        print("error: STATE_ENCRYPTION_KEY is not configured", file=sys.stderr)
        return 2
    try:
        validate_fernet_key(key)
        keys = [key]
        previous = os.environ.get("STATE_ENCRYPTION_KEY_PREVIOUS", "").strip()
        if previous:
            validate_fernet_key(previous)
            keys.append(previous)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = (args.repo or os.environ.get("GITHUB_REPOSITORY", "")).strip()
    if not token or not repo:
        print("error: GITHUB_TOKEN or repository is missing", file=sys.stderr)
        return 2
    event = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    if event and event != "workflow_dispatch":
        print(f"error: restore refused for untrusted event '{event}'", file=sys.stderr)
        return 1
    ref = args.ref.strip() if args.ref is not None else os.environ.get("GITHUB_REF_NAME", "").strip() or None
    bootstrap = os.environ.get("STATE_BOOTSTRAP", "").strip().lower() in {"fresh", "true", "1"}
    try:
        async with aiohttp.ClientSession(
            trust_env=False,
            connector=aiohttp.TCPConnector(limit=5),
            timeout=aiohttp.ClientTimeout(total=None, connect=20, sock_connect=20, sock_read=120),
        ) as session:
            outcome = await restore(
                session,
                repo=repo,
                token=token,
                keys=keys,
                ref=ref,
                dest=Path(args.dest),
                workflow_file=args.workflow,
                branch=args.branch,
                bootstrap=bootstrap,
            )
    except (RestoreError, aiohttp.ClientError, TimeoutError, OSError, ValueError) as exc:
        print(f"state restore failed: {exc}", file=sys.stderr)
        return 1
    if outcome == "fresh":
        print("no prior backup found and bootstrap is enabled; starting a fresh database")
    else:
        print(f"state {outcome}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restore the newest verified encrypted SQLite state")
    parser.add_argument("--dest", default="data/state.db")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--ref", default=None)
    parser.add_argument("--workflow", default="run-bot.yml")
    parser.add_argument("--branch", default=os.environ.get("STATE_BACKUP_BRANCH", "state-backups"))
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
