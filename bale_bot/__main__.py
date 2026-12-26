from __future__ import annotations

import asyncio
import logging
import shutil
import signal
import sys

from .ads import AdService
from .api import BaleAPI, BaleError
from .backups import BackupManager
from .bot import Bot
from .broadcasts import BroadcastService
from .config import Config, ConfigError
from .delivery import Delivery
from .http import SafeFetcher
from .jobs import JobManager
from .payments import PaymentService
from .quota import QuotaService
from .storage import Database

log = logging.getLogger("bale_bot")
EXIT_RESTORE = 42


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    for noisy in ("aiosqlite", "aiohttp.access", "aiohttp.client", "yt_dlp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def run(config: Config) -> int:
    config.temp_root.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(config.temp_root / "jobs", ignore_errors=True)
    config.restore_flag_path.unlink(missing_ok=True)
    db = Database(config.state_path, max_state_bytes=config.max_state_bytes)
    await db.connect()
    fetcher = SafeFetcher()
    api = BaleAPI(config.bot_token)
    delivery = Delivery(api, config)
    quota = QuotaService(db)
    manager = JobManager(db, config, quota, fetcher, delivery)
    backups = BackupManager(db, config)
    payments = PaymentService(api, config, db, quota, backups, delivery)
    ads = AdService(db, api, delivery)
    broadcasts = BroadcastService(db, api, delivery)
    bot = Bot(config, db, api, quota, manager, delivery, backups, payments, ads, broadcasts)
    loop = asyncio.get_running_loop()

    def _stop(*_args: object) -> None:
        bot.request_stop()

    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            try:
                signal.signal(sig, lambda *_a: loop.call_soon_threadsafe(_stop))
            except (ValueError, OSError):  # pragma: no cover
                pass
    exit_code = 0
    try:
        try:
            me = await api.get_me()
            log.info("connected to Bale as @%s", (me or {}).get("username") or "bot")
        except BaleError as exc:
            log.warning("getMe failed at startup: %s", exc)
        await bot.run()
        if backups.restore_requested:
            exit_code = EXIT_RESTORE
            log.warning("restore requested; exiting with code %s for workflow handoff", EXIT_RESTORE)
        elif backups.configured:
            try:
                info = await backups.backup_now(reason="shutdown")
                log.info("shutdown checkpoint published: %s", info["name"])
            except Exception as exc:  # noqa: BLE001
                log.error("shutdown checkpoint failed: %s", exc)
    finally:
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError):  # pragma: no cover
                pass
        await backups.close()
        await fetcher.close()
        await api.close()
        await db.close()
    return exit_code


def main(argv: list[str] | None = None) -> int:
    _configure_logging()
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        return asyncio.run(run(config))
    except KeyboardInterrupt:  # pragma: no cover
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
