from time import time

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
)

from app.database import Database, execute

ADMINS = {"creator", "administrator"}


class Denied(Exception):
    pass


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


async def connect_chat(db: Database, bot: Bot, user: int, chat) -> None:
    await require_admin(bot, chat.id, user)
    if chat.type not in {"channel", "group", "supergroup"}:
        raise Denied("Поддерживаются каналы и группы.")
    now = int(time())
    async with db.transaction() as connection:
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
