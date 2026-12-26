from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from typing import Any
from urllib.parse import quote

import aiohttp

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ACTIVE_STATUSES = {"in_progress", "queued", "waiting", "requested", "pending"}


class DispatchError(Exception):
    pass


class DispatchAmbiguous(Exception):
    pass


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "bale-bot-dispatch",
    }


async def _request(
    session: aiohttp.ClientSession,
    method: str,
    path: str,
    token: str,
    *,
    body: dict[str, Any] | None = None,
    allow_404: bool = False,
) -> tuple[int, Any]:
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
            return status, None
        if not 200 <= status < 300:
            raise DispatchError(f"GitHub API {method} {path.split('?')[0]} failed with HTTP {status}: {text[:200]}")
        if not text.strip():
            return status, {}
        try:
            return status, json.loads(text)
        except ValueError:
            return status, {}


def validate_repo(repo: str) -> str:
    if not REPO_RE.match(repo):
        raise DispatchError(f"invalid repository name: {repo!r}")
    return repo


async def resolve_default_branch(session: aiohttp.ClientSession, repo: str, token: str) -> str:
    _, data = await _request(session, "GET", f"/repos/{repo}", token)
    if not isinstance(data, dict):
        raise DispatchError("repository metadata is invalid")
    full_name = str(data.get("full_name") or "")
    if full_name and full_name.lower() != repo.lower():
        raise DispatchError("repository identity does not match configuration")
    branch = data.get("default_branch")
    if not isinstance(branch, str) or not branch:
        raise DispatchError("could not resolve default branch")
    return branch


async def ensure_workflow(session: aiohttp.ClientSession, repo: str, token: str, workflow_file: str) -> int:
    _, data = await _request(
        session, "GET", f"/repos/{repo}/actions/workflows/{quote(workflow_file, safe='')}", token, allow_404=True
    )
    if not isinstance(data, dict) or not isinstance(data.get("id"), int):
        raise DispatchError(f"workflow '{workflow_file}' was not found")
    if data.get("path") != f".github/workflows/{workflow_file}":
        raise DispatchError(f"workflow path mismatch: {data.get('path')!r}")
    return int(data["id"])


async def has_active_run(
    session: aiohttp.ClientSession, repo: str, token: str, workflow_id: int, branch: str, current_run_id: int | None
) -> bool:
    _, data = await _request(
        session,
        "GET",
        f"/repos/{repo}/actions/workflows/{workflow_id}/runs"
        f"?branch={quote(branch, safe='')}&event=workflow_dispatch&per_page=50",
        token,
    )
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return False
    for run in runs:
        if not isinstance(run, dict):
            continue
        if current_run_id is not None and run.get("id") == current_run_id:
            continue
        if str(run.get("status") or "") in ACTIVE_STATUSES:
            return True
    return False


async def dispatch_workflow(
    session: aiohttp.ClientSession,
    repo: str,
    token: str,
    workflow_file: str,
    branch: str,
    *,
    reason: str,
    parent_run_id: str,
) -> None:
    try:
        status, _ = await _request(
            session,
            "POST",
            f"/repos/{repo}/actions/workflows/{quote(workflow_file, safe='')}/dispatches",
            token,
            body={
                "ref": branch,
                "inputs": {"reason": (reason or "rollover")[:120], "parent_run_id": (parent_run_id or "")[:40]},
            },
        )
    except (DispatchError, aiohttp.ClientError, TimeoutError, OSError) as exc:
        raise DispatchAmbiguous(f"dispatch result is uncertain: {exc}") from exc
    if status not in {201, 202, 204}:
        raise DispatchAmbiguous(f"unexpected dispatch status HTTP {status}")


async def dispatch_next(
    session: aiohttp.ClientSession,
    *,
    repo: str,
    token: str,
    ref: str,
    workflow_file: str,
    reason: str,
    current_run_id: int | None,
) -> str:
    validate_repo(repo)
    default_branch = await resolve_default_branch(session, repo, token)
    if ref != default_branch:
        raise DispatchError(f"refusing to dispatch from non-default branch '{ref}' (default is '{default_branch}')")
    workflow_id = await ensure_workflow(session, repo, token, workflow_file)
    if await has_active_run(session, repo, token, workflow_id, default_branch, current_run_id):
        return "existing"
    try:
        await dispatch_workflow(
            session,
            repo,
            token,
            workflow_file,
            default_branch,
            reason=reason,
            parent_run_id=str(current_run_id) if current_run_id is not None else "",
        )
    except DispatchAmbiguous as exc:
        print(f"warning: {exc}", file=sys.stderr)
        return "ambiguous"
    return "dispatched"


async def _run(args: argparse.Namespace) -> int:
    enabled = os.environ.get("BOT_ENABLED", "").strip().lower() == "true"
    if not enabled:
        print("BOT_ENABLED is not 'true'; skipping dispatch")
        return 0
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = (args.repo or os.environ.get("GITHUB_REPOSITORY", "")).strip()
    if not token or not repo:
        print("error: GITHUB_TOKEN or repository is missing", file=sys.stderr)
        return 2
    current = args.current_run_id if args.current_run_id is not None else os.environ.get("GITHUB_RUN_ID", "")
    current_run_id = int(current) if str(current).isdigit() else None
    try:
        async with aiohttp.ClientSession(
            trust_env=False,
            connector=aiohttp.TCPConnector(limit=5),
            timeout=aiohttp.ClientTimeout(total=60),
        ) as session:
            outcome = await dispatch_next(
                session,
                repo=repo,
                token=token,
                ref=args.ref,
                workflow_file=args.workflow,
                reason=args.reason,
                current_run_id=current_run_id,
            )
    except (DispatchError, aiohttp.ClientError, TimeoutError, OSError, ValueError) as exc:
        print(f"successor dispatch failed: {exc}", file=sys.stderr)
        return 1
    if outcome == "existing":
        print("a bot run is already active; no successor dispatched")
    elif outcome == "ambiguous":
        print("dispatch was accepted with uncertainty; watchdog will reconcile if needed")
    else:
        print(f"successor run dispatched on default branch (reason={args.reason})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dispatch the next bounded bot run on the default branch")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF_NAME", ""))
    parser.add_argument("--workflow", default="run-bot.yml")
    parser.add_argument("--reason", default="rollover")
    parser.add_argument("--current-run-id", default=None)
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
