import asyncio
import logging
from math import ceil
from time import monotonic, time

from aiogram import Bot, Dispatcher
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramBadRequest,
    TelegramConflictError,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.methods import (
    ApproveChatJoinRequest,
    BanChatMember,
    CreateChatInviteLink,
    LeaveChat,
    PromoteChatMember,
    UnbanChatMember,
)

from app.chats import Denied, require_admin
from app.config import Settings
from app.database import Database, execute, rows
from app.detection import DAY
from app.telegram_ui import keyboard, screen

logger = logging.getLogger(__name__)


class TelegramRateLimit(BaseRequestMiddleware):
    def __init__(self) -> None:
        self.resume_at = 0.0

    async def __call__(self, make_request, bot, method):
        while self.resume_at > monotonic():
            if isinstance(
                method,
                (
                    ApproveChatJoinRequest,
                    BanChatMember,
                    CreateChatInviteLink,
                    LeaveChat,
                    PromoteChatMember,
                    UnbanChatMember,
                ),
            ):
                raise TelegramRetryAfter(
                    method=method,
                    message="Rate limit active",
                    retry_after=max(1, ceil(self.resume_at - monotonic())),
                )
            await asyncio.sleep(self.resume_at - monotonic())
        if (
            isinstance(method, BanChatMember)
            and isinstance(method.until_date, int)
            and method.until_date - time() < 120
        ):
            raise TelegramBadRequest(
                method=method, message="Temporary restriction is too close to expiry"
            )
        try:
            return await make_request(bot, method)
        except TelegramRetryAfter as issue:
            self.resume_at = max(self.resume_at, monotonic() + issue.retry_after + 1)
            raise


async def poll(bot: Bot, dispatcher: Dispatcher) -> None:
    allowed_updates = dispatcher.resolve_used_update_types()
    offset = None
    offset_updated_at = monotonic()
    delay = 1
    while True:
        try:
            if offset is not None and monotonic() - offset_updated_at >= DAY:
                offset = None
            updates = await bot.get_updates(
                offset=offset, timeout=25, allowed_updates=allowed_updates
            )
            if not updates:
                offset = None
            for update in updates:
                try:
                    await dispatcher.feed_update(bot, update)
                except (
                    TelegramForbiddenError,
                    TelegramBadRequest,
                    TelegramMigrateToChat,
                    TelegramNotFound,
                ) as issue:
                    logger.warning(
                        "Telegram rejected an update response: %s", type(issue).__name__
                    )
                offset = update.update_id + 1
                offset_updated_at = monotonic()
            delay = 1
        except (TelegramUnauthorizedError, TelegramConflictError):
            raise
        except TelegramRetryAfter as issue:
            await asyncio.sleep(issue.retry_after + 1)
        except (
            TelegramNetworkError,
            TelegramServerError,
            ClientDecodeError,
            OSError,
            TimeoutError,
        ) as issue:
            logger.warning("Retrying polling after %s", type(issue).__name__)
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)


async def notify(db: Database, bot: Bot) -> bool:
    entry = await db.one(
        """
        SELECT n.*,c.title FROM notifications n JOIN chats c ON c.id=n.chat_id
        WHERE n.status='pending' AND n.next_at<=:now AND c.active=1 ORDER BY n.id LIMIT 1
    """,
        now=int(time()),
    )
    if not entry:
        return False
    next_at = 0
    try:
        await require_admin(bot, entry["chat_id"], entry["user_id"])
        destination = "incident" if entry["ref_kind"] == "incident" else "scanjob"
        view = screen(
            "incident" if destination == "incident" else "scan",
            entry["title"],
            entry["message"],
        )
        await bot.send_message(
            entry["user_id"],
            **view.as_kwargs(),
            reply_markup=keyboard(
                [("Подробнее", f"{destination}:{entry['chat_id']}:{entry['ref_id']}")],
            ),
        )
        status = "sent"
    except (
        Denied,
        TelegramForbiddenError,
        TelegramBadRequest,
        TelegramMigrateToChat,
        TelegramNotFound,
    ):
        status = "unavailable"
    except TelegramRetryAfter as issue:
        status, next_at = "pending", int(time()) + issue.retry_after + 1
    except (
        TelegramNetworkError,
        TelegramServerError,
        ClientDecodeError,
        OSError,
        TimeoutError,
    ):
        status, next_at = "pending", int(time()) + 30
    await db.write(
        "UPDATE notifications SET status=:status,next_at=:next_at WHERE id=:id",
        status=status,
        next_at=next_at,
        id=entry["id"],
    )
    return True


async def cleanup(db: Database, settings: Settings) -> None:
    cutoff = int(time()) - settings.retention_days * DAY
    async with db.transaction() as connection:
        for table, stamp in (
            ("member_events", "happened_at"),
            ("behavior_events", "happened_at"),
            ("chat_members", "seen_at"),
            ("risk_assessments", "created_at"),
            ("audit_logs", "created_at"),
            ("moderation_actions", "created_at"),
            ("feedback_labels", "created_at"),
            ("detected_incidents", "created_at"),
            ("join_challenges", "created_at"),
            ("campaign_requests", "created_at"),
        ):
            await execute(
                connection, f"DELETE FROM {table} WHERE {stamp}<:cutoff", cutoff=cutoff
            )
        await execute(
            connection,
            "DELETE FROM moderation_confirmations WHERE expires_at<=:now",
            now=int(time()),
        )
        await execute(
            connection,
            "DELETE FROM chat_disconnect_confirmations WHERE expires_at<=:now",
            now=int(time()),
        )
        await execute(
            connection,
            "DELETE FROM admin_appointments WHERE expires_at<=:now",
            now=int(time()),
        )
        await execute(
            connection,
            "DELETE FROM disconnected_chats WHERE disconnected_at<:cutoff",
            cutoff=int(time()) - 2 * DAY,
        )
        await execute(
            connection, "DELETE FROM scan_jobs WHERE created_at<:cutoff", cutoff=cutoff
        )
        await execute(
            connection,
            "DELETE FROM advertising_campaigns WHERE ends_at<:cutoff",
            cutoff=cutoff,
        )
        await execute(
            connection,
            """
            DELETE FROM notifications WHERE
              (ref_kind='incident' AND NOT EXISTS(SELECT 1 FROM detected_incidents WHERE id=ref_id)) OR
              (ref_kind='scan' AND NOT EXISTS(SELECT 1 FROM scan_jobs WHERE id=ref_id))
        """,
        )
        retained = {
            row["id"]
            for row in await rows(
                connection, "SELECT id FROM scan_jobs WHERE status='done'"
            )
        }
    for path in settings.reports_dir.glob("scan-*.csv"):
        ident = path.stem.removeprefix("scan-")
        try:
            if (
                ident.isdecimal()
                and int(ident) not in retained
                and path.stat().st_mtime < time() - 60
            ):
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        except OSError as issue:
            logger.warning(
                "Could not remove an expired report (%s)", type(issue).__name__
            )


async def background(db, bot, scanner, settings) -> None:
    cleanup_at = monotonic() + 3600
    while True:
        sent = await notify(db, bot)
        scanned = await scanner.step()
        if monotonic() >= cleanup_at:
            await cleanup(db, settings)
            cleanup_at = monotonic() + 3600
        await asyncio.sleep(0.25 if sent or scanned else 1)
