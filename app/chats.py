import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from secrets import token_urlsafe
from time import time

from aiogram import Bot
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
)

from app.database import Database, execute, rows

ADMINS = {"creator", "administrator"}
DISCONNECT_CONFIRMATION_SECONDS = 180
logger = logging.getLogger(__name__)


class Denied(Exception):
    pass


@dataclass(frozen=True)
class DisconnectResult:
    left_chat: bool
    reports_removed: bool


def member_present(member) -> bool:
    return member.status in ADMINS | {"member"} or (
        member.status == "restricted" and bool(getattr(member, "is_member", False))
    )


async def require_admin(bot: Bot, chat_id: int, user_id: int, right: str | None = None):
    try:
        bot_member = await bot.get_chat_member(chat_id, bot.id)
        if (
            bot_member.status not in ADMINS
            or bot_member.user.id != bot.id
            or not bot_member.user.is_bot
        ):
            raise Denied("Назначьте бота администратором чата.")
        member = await bot.get_chat_member(chat_id, user_id)
        if (
            member.status not in ADMINS
            or member.user.id != user_id
            or member.user.is_bot
        ):
            raise Denied("Действие доступно администраторам этого чата.")
        if right and any(
            m.status != "creator" and not getattr(m, right, False)
            for m in (member, bot_member)
        ):
            raise Denied("Для действия требуется соответствующее право у вас и у бота.")
        return member
    except (
        TelegramBadRequest,
        TelegramForbiddenError,
        TelegramMigrateToChat,
        TelegramNotFound,
    ) as failure:
        raise Denied("Telegram не подтвердил права в этом чате.") from failure


async def invalidate_chat_reviews(connection, chat_id: int) -> None:
    await execute(
        connection,
        """
        UPDATE risk_assessments SET action='stale' WHERE chat_id=:chat AND action='review' AND source_message_id IS NOT NULL
    """,
        chat=chat_id,
    )
    await execute(
        connection,
        """
        UPDATE moderation_confirmations SET consumed_at=unixepoch() WHERE chat_id=:chat AND consumed_at IS NULL
    """,
        chat=chat_id,
    )
    await execute(
        connection,
        """
        UPDATE join_challenges SET status='stale' WHERE chat_id=:chat AND status IN ('queued','sent','verified')
    """,
        chat=chat_id,
    )


async def deactivate_chat(db: Database, chat_id: int) -> None:
    async with db.transaction() as connection:
        await execute(
            connection, "UPDATE chats SET active=0 WHERE id=:chat", chat=chat_id
        )
        await invalidate_chat_reviews(connection, chat_id)
        await execute(
            connection,
            "DELETE FROM chat_disconnect_confirmations WHERE chat_id=:chat",
            chat=chat_id,
        )
        await execute(
            connection,
            """
            UPDATE scan_progress SET revision=revision+1 WHERE job_id IN (
                SELECT id FROM scan_jobs WHERE chat_id=:chat AND status IN ('queued','running')
            )
        """,
            chat=chat_id,
        )
        await execute(
            connection,
            """
            UPDATE scan_jobs SET status='paused',error='Чат отключён. Переподключите чат и продолжите аудит.'
            WHERE chat_id=:chat AND status IN ('queued','running')
        """,
            chat=chat_id,
        )


async def prepare_disconnect(db: Database, bot: Bot, chat: int, actor: int) -> str:
    await _require_owner(bot, chat, actor)
    token = token_urlsafe(18)
    changed = await db.write(
        """
        INSERT INTO chat_disconnect_confirmations(chat_id,actor_id,token,expires_at)
        SELECT id,:actor,:token,:expires FROM chats WHERE id=:chat
        ON CONFLICT(chat_id) DO UPDATE SET actor_id=excluded.actor_id,token=excluded.token,expires_at=excluded.expires_at
    """,
        chat=chat,
        actor=actor,
        token=token,
        expires=int(time()) + DISCONNECT_CONFIRMATION_SECONDS,
    )
    if not changed:
        raise Denied("Чат уже отключён.")
    return token


async def cancel_disconnect(db: Database, chat: int, actor: int, token: str) -> None:
    await db.write(
        """
        DELETE FROM chat_disconnect_confirmations WHERE chat_id=:chat AND actor_id=:actor AND token=:token
    """,
        chat=chat,
        actor=actor,
        token=token,
    )


async def disconnect_chat(
    db: Database, bot: Bot, chat: int, actor: int, token: str, reports_dir: Path
) -> DisconnectResult:
    await _require_owner(bot, chat, actor)
    async with db.transaction() as connection:
        now = int(time())
        confirmed = await execute(
            connection,
            """
            DELETE FROM chat_disconnect_confirmations WHERE chat_id=:chat AND actor_id=:actor AND token=:token
            AND expires_at>:now
        """,
            chat=chat,
            actor=actor,
            token=token,
            now=now,
        )
        if not confirmed.rowcount:
            raise Denied("Подтверждение истекло, отменено или уже использовано.")
        reports = await rows(
            connection, "SELECT id FROM scan_jobs WHERE chat_id=:chat", chat=chat
        )
        await execute(
            connection,
            """
            INSERT INTO disconnected_chats VALUES(:chat,:now) ON CONFLICT(chat_id)
            DO UPDATE SET disconnected_at=excluded.disconnected_at
        """,
            chat=chat,
            now=now,
        )
        await execute(connection, "DELETE FROM chats WHERE id=:chat", chat=chat)

    reports_removed = await asyncio.to_thread(
        _remove_reports, reports_dir, [r["id"] for r in reports]
    )
    try:
        left_chat = await bot.leave_chat(chat)
    except (TelegramAPIError, ClientDecodeError, OSError, TimeoutError) as issue:
        logger.warning(
            "Telegram chat exit was not confirmed (%s)", type(issue).__name__
        )
        left_chat = False
    return DisconnectResult(left_chat, reports_removed)


def _remove_reports(directory: Path, scan_ids: list[int]) -> bool:
    removed = True
    for scan_id in scan_ids:
        try:
            (directory / f"scan-{scan_id}.csv").unlink(missing_ok=True)
        except OSError as issue:
            logger.warning(
                "Could not remove a disconnected chat report (%s)", type(issue).__name__
            )
            removed = False
    return removed


async def _require_owner(bot: Bot, chat: int, actor: int) -> None:
    admin = await require_admin(bot, chat, actor)
    if admin.status != "creator":
        raise Denied("Удалить данные чата может его владелец.")


async def connect_chat(
    db: Database, bot: Bot, user: int, chat, *, event_at: int | None = None
) -> None:
    await require_admin(bot, chat.id, user)
    if chat.type not in {"channel", "group", "supergroup"}:
        raise Denied("Поддерживаются каналы и группы.")
    now = int(time())
    async with db.transaction() as connection:
        if event_at is not None and await rows(
            connection,
            """
            SELECT 1 FROM disconnected_chats WHERE chat_id=:chat AND disconnected_at>=:event_at
        """,
            chat=chat.id,
            event_at=event_at,
        ):
            raise Denied("Чат отключён после этого обновления Telegram.")
        await execute(
            connection,
            "DELETE FROM disconnected_chats WHERE chat_id=:chat",
            chat=chat.id,
        )
        initial = (
            await execute(
                connection,
                """
            SELECT active FROM chats WHERE id=:chat
        """,
                chat=chat.id,
            )
        ).scalar_one_or_none()
        await execute(
            connection,
            "INSERT INTO users VALUES(:user,:at) ON CONFLICT(id) DO NOTHING",
            user=user,
            at=now,
        )
        await execute(
            connection,
            """
            INSERT INTO chats(id,kind,title,username,connected_at) VALUES(:chat,:kind,:title,:username,:at)
            ON CONFLICT(id) DO UPDATE SET kind=excluded.kind,title=excluded.title,username=excluded.username,
            active=1
        """,
            chat=chat.id,
            kind=chat.type,
            title=chat.title or str(chat.id),
            username=chat.username,
            at=now,
        )
        await execute(
            connection,
            "INSERT INTO chat_settings(chat_id) VALUES(:chat) ON CONFLICT DO NOTHING",
            chat=chat.id,
        )
        subscription = await execute(
            connection,
            """
            INSERT INTO chat_admins VALUES(:chat,:user) ON CONFLICT DO NOTHING
        """,
            chat=chat.id,
            user=user,
        )
        if subscription.rowcount or not initial:
            await execute(
                connection,
                """
                INSERT INTO audit_logs(chat_id,actor_id,action,created_at) VALUES(:chat,:user,'connected',:at)
            """,
                chat=chat.id,
                user=user,
                at=now,
            )
