from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ACTIVE_STATUSES = {"in_progress", "queued", "waiting", "requested", "pending"}
BLOCKING_CONCLUSIONS = {"failure", "timed_out", "cancelled", "startup_failure", "action_required"}


class WatchdogError(Exception):
    pass


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": "bale-bot-watchdog",
    }


def _request(
    method: str, path: str, token: str, *, body: dict[str, Any] | None = None, timeout: float = 40
) -> tuple[int, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{API_ROOT}{path}", data=data, method=method)
    for key, value in _headers(token).items():
        request.add_header(key, value)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = int(response.status)
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        raw = exc.read().decode("utf-8", errors="replace")
        if status != 404:
            raise WatchdogError(f"GitHub API {method} {path.split('?')[0]} failed with HTTP {status}: {raw[:200]}") from exc
        return status, None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WatchdogError(f"GitHub API request failed: {exc}") from exc
    if not 200 <= status < 300:
        raise WatchdogError(f"GitHub API {method} {path.split('?')[0]} failed with HTTP {status}: {raw[:200]}")
    if not raw.strip():
        return status, {}
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, {}


def _repo_info(repo: str, token: str) -> dict[str, Any]:
    if not REPO_RE.match(repo):
        raise WatchdogError(f"invalid repository name: {repo!r}")
    _, data = _request("GET", f"/repos/{repo}", token)
    if not isinstance(data, dict):
        raise WatchdogError("repository metadata is invalid")
    full_name = str(data.get("full_name") or "")
    if full_name and full_name.lower() != repo.lower():
        raise WatchdogError("repository identity does not match configuration")
    return data


def _workflow_id(repo: str, token: str, workflow_file: str) -> int | None:
    status, data = _request("GET", f"/repos/{repo}/actions/workflows/{urllib.parse.quote(workflow_file, safe='')}", token)
    if status == 404 or not isinstance(data, dict) or not isinstance(data.get("id"), int):
        return None
    if data.get("path") != f".github/workflows/{workflow_file}":
        raise WatchdogError(f"workflow path mismatch: {data.get('path')!r}")
    return int(data["id"])


def evaluate(
    *,
    bot_enabled: bool,
    default_branch: str,
    ref: str,
    workflow_id: int | None,
    runs: list[dict[str, Any]],
    dry_run: bool = False,
) -> str:
    if not bot_enabled:
        return "disabled"
    if ref != default_branch:
        return "wrong-ref"
    if workflow_id is None:
        return "missing-workflow"
    for run in runs:
        if str(run.get("status") or "") in ACTIVE_STATUSES:
            return "existing"
    completed = [run for run in runs if str(run.get("status") or "") == "completed"]
    if completed:
        completed.sort(key=lambda r: (str(r.get("created_at") or ""), int(r.get("id") or 0)), reverse=True)
        latest = completed[0]
        if str(latest.get("conclusion") or "") in BLOCKING_CONCLUSIONS:
            return "blocked"
    if dry_run:
        return "would-dispatch"
    return "dispatch"


def run_watchdog(*, repo: str, ref: str, workflow_file: str, token: str, bot_enabled: bool, dry_run: bool) -> str:
    if not bot_enabled:
        return "disabled"
    info = _repo_info(repo, token)
    default_branch = str(info.get("default_branch") or "")
    if not default_branch:
        raise WatchdogError("could not resolve default branch")
    if not bot_enabled:
        return evaluate(bot_enabled=False, default_branch=default_branch, ref=ref, workflow_id=None, runs=[])
    if ref != default_branch:
        return evaluate(bot_enabled=True, default_branch=default_branch, ref=ref, workflow_id=None, runs=[])
    workflow_id = _workflow_id(repo, token, workflow_file)
    if workflow_id is None:
        return "missing-workflow"
    _, data = _request(
        "GET",
        f"/repos/{repo}/actions/workflows/{workflow_id}/runs"
        f"?branch={urllib.parse.quote(default_branch, safe='')}&event=workflow_dispatch&per_page=30",
        token,
    )
    runs = data.get("workflow_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        runs = []
    decision = evaluate(
        bot_enabled=True,
        default_branch=default_branch,
        ref=ref,
        workflow_id=workflow_id,
        runs=[run for run in runs if isinstance(run, dict)],
        dry_run=dry_run,
    )
    if decision == "dispatch":
        try:
            _request(
                "POST",
                f"/repos/{repo}/actions/workflows/{urllib.parse.quote(workflow_file, safe='')}/dispatches",
                token,
                body={"ref": default_branch, "inputs": {"reason": "watchdog", "parent_run_id": ""}},
            )
        except WatchdogError:
            return "ambiguous"
        return "dispatched"
    return decision


def _run(args: argparse.Namespace) -> int:
    bot_enabled = os.environ.get("BOT_ENABLED", "").strip().lower() == "true"
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = (args.repo or os.environ.get("GITHUB_REPOSITORY", "")).strip()
    if not token or not repo:
        print("error: GITHUB_TOKEN or repository is missing", file=sys.stderr)
        return 2
    try:
        decision = run_watchdog(
            repo=repo,
            ref=args.ref,
            workflow_file=args.workflow,
            token=token,
            bot_enabled=bot_enabled,
            dry_run=args.dry_run,
        )
    except (WatchdogError, ValueError) as exc:
        print(f"watchdog failed: {exc}", file=sys.stderr)
        return 1
    print(f"watchdog decision: {decision}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ensure the bounded bot workflow keeps running on the default branch")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--ref", default=os.environ.get("GITHUB_REF_NAME", ""))
    parser.add_argument("--workflow", default="run-bot.yml")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
