from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

try:
    from cryptography.fernet import Fernet
except ImportError:  # pragma: no cover - surfaced by from_env
    Fernet = None  # type: ignore[assignment]

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore[assignment]


class ConfigError(ValueError):
    pass


def validate_fernet_key(value: str) -> str:
    key = (value or "").strip()
    if not key or Fernet is None:
        raise ConfigError("STATE_ENCRYPTION_KEY is not configured")
    try:
        Fernet(key.encode("ascii"))
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise ConfigError("STATE_ENCRYPTION_KEY is not a valid Fernet key") from exc
    return key


def _int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def parse_user_ids(raw: str) -> frozenset[int]:
    result = set()
    for part in raw.replace(" ", "").split(","):
        if not part:
            continue
        try:
            value = int(part)
        except ValueError as exc:
            raise ConfigError("OWNER_IDS must contain numeric Bale user IDs") from exc
        if value <= 0:
            raise ConfigError("OWNER_IDS must contain positive IDs")
        result.add(value)
    return frozenset(result)


@dataclass(frozen=True, slots=True)
class Config:
    bot_token: str
    owners: frozenset[int]
    state_key: str
    state_key_previous: str | None = None
    state_path: Path = Path("data/state.db")
    temp_root: Path = Path("tmp/bale-bot")
    backup_repository: str | None = None
    backup_token: str | None = None
    backup_branch: str = "state-backups"
    backup_required: bool = False
    backup_interval: int = 600
    upload_limit: int = 19_000_000
    photo_limit: int = 9_500_000
    max_state_bytes: int = 64 * 1024 * 1024
    deadline_epoch: float | None = None
    segment_seconds: int = 3000
    bootstrap: bool = False
    bootstrap_sentinel: str | None = None
    restore_flag_path: Path = Path("checkpoint/restore.flag")
    youtube_proxy: str | None = None
    youtube_cookies: str | None = None
    google_api_key: str | None = None
    google_cse_id: str | None = None
    github_token: str | None = None
    payment_provider_token: str | None = None

    @property
    def payments_configured(self) -> bool:
        return bool(self.payment_provider_token)

    @property
    def backups_configured(self) -> bool:
        return bool(self.backup_repository and self.backup_token)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        if env is None:
            if load_dotenv is not None:
                load_dotenv(override=False)
            env = os.environ
        token = env.get("BALE_BOT_TOKEN", "").strip()
        if not token or any(ch.isspace() for ch in token) or not re.fullmatch(r"[A-Za-z0-9_:.-]+", token):
            raise ConfigError("BALE_BOT_TOKEN is missing or has an unexpected format")
        owners = parse_user_ids(env.get("OWNER_IDS", "") or env.get("ADMIN_IDS", ""))
        key = validate_fernet_key(env.get("STATE_ENCRYPTION_KEY", ""))
        previous = env.get("STATE_ENCRYPTION_KEY_PREVIOUS", "").strip()
        previous = validate_fernet_key(previous) if previous else None
        repo = env.get("STATE_BACKUP_REPOSITORY", "").strip() or env.get("GITHUB_REPOSITORY", "").strip() or None
        if repo is not None and not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ConfigError("STATE_BACKUP_REPOSITORY must have owner/repository form")
        backup_token = env.get("STATE_BACKUP_TOKEN", "").strip() or env.get("GITHUB_TOKEN", "").strip() or None
        backup_required = _bool(env, "STATE_BACKUP_REQUIRED", False)
        if backup_required and (not repo or not backup_token):
            raise ConfigError("Repository backups are required but repository/token are missing")
        branch = env.get("STATE_BACKUP_BRANCH", "state-backups").strip()
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", branch) or branch.startswith("/") or ".." in branch:
            raise ConfigError("STATE_BACKUP_BRANCH is invalid")
        deadline_raw = env.get("BOT_DEADLINE_EPOCH", "").strip()
        try:
            deadline = float(deadline_raw) if deadline_raw else None
        except ValueError as exc:
            raise ConfigError("BOT_DEADLINE_EPOCH must be a Unix timestamp") from exc
        google_key = env.get("GOOGLE_API_KEY", "").strip() or None
        google_cx = env.get("GOOGLE_CSE_ID", "").strip() or None
        if bool(google_key) != bool(google_cx):
            raise ConfigError("GOOGLE_API_KEY and GOOGLE_CSE_ID must be set together")
        sentinel = env.get("STATE_RESTORE_SENTINEL", "restore_state").strip() or None
        return cls(
            bot_token=token,
            owners=owners,
            state_key=key,
            state_key_previous=previous,
            state_path=Path(env.get("STATE_DB", "data/state.db")),
            temp_root=Path(env.get("TEMP_ROOT", "tmp/bale-bot")),
            backup_repository=repo,
            backup_token=backup_token,
            backup_branch=branch,
            backup_required=backup_required,
            backup_interval=_int(env, "STATE_BACKUP_INTERVAL", 600, 30, 86400),
            upload_limit=_int(env, "BALE_UPLOAD_LIMIT_BYTES", 19_000_000, 100_000, 100_000_000),
            photo_limit=_int(env, "BALE_PHOTO_LIMIT_BYTES", 9_500_000, 100_000, 50_000_000),
            max_state_bytes=_int(env, "STATE_MAX_BYTES", 64 * 1024 * 1024, 1_000_000, 256 * 1024 * 1024),
            deadline_epoch=deadline,
            segment_seconds=_int(env, "SEGMENT_SECONDS", 3000, 30, 21000),
            bootstrap=env.get("STATE_BOOTSTRAP", "").strip().lower() in {"fresh", "true", "1"},
            bootstrap_sentinel=sentinel,
            restore_flag_path=Path(env.get("RESTORE_FLAG_FILE", "checkpoint/restore.flag")),
            youtube_proxy=env.get("YOUTUBE_PROXY", "").strip() or None,
            youtube_cookies=env.get("YOUTUBE_COOKIES", "").strip() or None,
            google_api_key=google_key,
            google_cse_id=google_cx,
            github_token=env.get("GITHUB_SERVICE_TOKEN", "").strip() or None,
            payment_provider_token=env.get("PAYMENT_PROVIDER_TOKEN", "").strip() or None,
        )
