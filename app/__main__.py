import argparse
import asyncio
import logging
import os
import signal

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.token import TokenValidationError
from filelock import FileLock
from filelock import Timeout as LockTimeout
from pydantic import ValidationError

from app import __version__
from app.bot_events import event_router
from app.bot_ui import ui_router
from app.config import Settings
from app.database import Database
from app.live import LiveProtection
from app.moderation import Moderation
from app.mtproto import MTProto
from app.removal_guard import serve_guard
from app.runtime import TelegramRateLimit, background, cleanup, poll
from app.scans import ScanWorker
from app.telegram_ui import PremiumEmojiFallback

logger = logging.getLogger("antiraid")


async def run(settings: Settings, *, check_storage: bool) -> None:
    settings.prepare_data_dir()
    lock = FileLock(settings.database_path.with_suffix(".lock"), timeout=0, mode=0o600)
    try:
        lock.acquire()
    except LockTimeout:
        if not check_storage:
            raise ValueError("AntiRaid уже запущен с этим DATA_DIR.") from None
        await check_running_storage(settings)
        return

    db = Database(settings.database_path)
    try:
        await db.initialize()
        if check_storage:
            row = await db.one("SELECT version_num FROM alembic_version")
            print(f"SQLite: {settings.database_path} · schema {row['version_num']}")
            return
        if not settings.bot_token:
            raise ValueError("BOT_TOKEN обязателен для запуска бота")
        await cleanup(db, settings)
        async with db.transaction() as connection:
            await connection.exec_driver_sql("""
                UPDATE moderation_actions SET status='unknown',finished_at=unixepoch() WHERE status='pending'
            """)
            await connection.exec_driver_sql("""
                UPDATE moderation_confirmations SET consumed_at=unixepoch() WHERE consumed_at IS NULL
            """)
            await connection.exec_driver_sql(
                "DELETE FROM chat_disconnect_confirmations"
            )
            await connection.exec_driver_sql("DELETE FROM admin_appointments")
            await connection.exec_driver_sql(
                "UPDATE campaign_requests SET status='unknown' WHERE status='pending'"
            )
        token = settings.bot_token.get_secret_value()
        async with Bot(token) as bot:
            bot.session.middleware(TelegramRateLimit())
            bot.session.middleware(PremiumEmojiFallback())
            mtproto = (
                MTProto(settings, token, bot.id)
                if settings.api_id and settings.api_hash
                else None
            )
            if mtproto is None:
                logger.warning("DeepScan requires API_ID and API_HASH")
            scanner = ScanWorker(db, bot, mtproto)
            dp = Dispatcher(
                db=db,
                settings=settings,
                scanner=scanner,
                live=LiveProtection(db, settings.join_windows),
                moderation=Moderation(db, bot, settings),
            )
            dp.include_router(event_router())
            dp.include_router(ui_router())
            try:
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(poll(bot, dp))
                    tasks.create_task(background(db, bot, scanner, settings))
                    if settings.operator_channel_id is not None:
                        tasks.create_task(serve_guard(db, settings.operator_channel_id))
            finally:
                if mtproto is not None:
                    await mtproto.close()
    finally:
        try:
            await db.close()
        finally:
            lock.release()


async def check_running_storage(settings: Settings) -> None:
    import sqlite3

    path = settings.database_path

    def check() -> str:
        from contextlib import closing

        try:
            with closing(
                sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            ) as connection:
                return connection.execute(
                    "SELECT version_num FROM alembic_version"
                ).fetchone()[0]
        except (sqlite3.Error, TypeError):
            raise ValueError(
                "SQLite ещё недоступна. Проверьте журнал запущенного AntiRaid."
            ) from None

    version = await asyncio.to_thread(check)
    print(f"SQLite: {path} · schema {version} · active process")


def main() -> None:
    parser = argparse.ArgumentParser(description="AntiRaid for Telegram")
    parser.add_argument("--version", action="version", version=f"AntiRaid {__version__}")
    parser.add_argument(
        "--check-storage",
        action="store_true",
        help="Apply migrations and check the SQLite path",
    )
    args = parser.parse_args()
    os.umask(0o077)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    for name in ("aiogram", "telethon"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    signal.signal(
        signal.SIGTERM, lambda _signum, _frame: signal.raise_signal(signal.SIGINT)
    )
    if not args.check_storage:
        logger.info("AntiRaid %s starting", __version__)
    try:
        asyncio.run(run(Settings(), check_storage=args.check_storage))
    except KeyboardInterrupt:
        return
    except ValidationError as issue:
        locations = [entry["loc"] for entry in issue.errors(include_input=False)]
        fields = ", ".join(
            dict.fromkeys(str(location[0]) for location in locations if location)
        )
        message = f"Некорректные параметры: {fields}"
        if any(
            location and location[0] == "service_admin_ids" for location in locations
        ):
            message += (
                "\nЗадайте SERVICE_ADMIN_IDS как положительный Telegram ID, например 123456789, "
                "несколько ID через запятую или [] для пустого списка."
            )
        raise SystemExit(message) from None
    except (ValueError, TokenValidationError) as issue:
        raise SystemExit(
            str(issue) if type(issue) is ValueError else "Некорректный BOT_TOKEN"
        ) from None
    except ExceptionGroup as group:
        fatal = group.subgroup(TelegramAPIError)
        if fatal is not None:
            logger.error(
                "Telegram request failed (%s)",
                ", ".join(type(issue).__name__ for issue in fatal.exceptions),
            )
        remaining = group.subgroup(
            lambda issue: not isinstance(issue, (TelegramAPIError, ExceptionGroup))
        )
        if remaining is not None:
            logger.error(
                "Service stopped (%s)",
                ", ".join(type(issue).__name__ for issue in remaining.exceptions),
            )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
