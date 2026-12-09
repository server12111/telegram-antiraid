from contextlib import suppress
from datetime import UTC, datetime
from time import time

from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramRetryAfter,
)

from app.chats import Denied, require_admin
from app.database import Database, execute, rows
from app.detection import hash_value


def utc_timestamp(value: str) -> int:
    try:
        return int(
            datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC).timestamp()
        )
    except ValueError as failure:
        raise Denied("Используйте дату в UTC в формате ГГГГ-ММ-ДДTчч:мм.") from failure


async def create_campaign(
    db: Database, bot, chat: int, actor: int, parts: list[str], *, message_id: int
) -> tuple[int, str]:
    start_raw, end_raw, expected_raw, name = parts
    starts_at = utc_timestamp(start_raw)
    ends_at = utc_timestamp(end_raw)
    if (
        not expected_raw.isascii()
        or not expected_raw.isdecimal()
        or len(expected_raw) > 8
    ):
        raise Denied("Ожидаемый прирост задаётся целым числом.")
    expected = int(expected_raw)
    if not 1 <= len(name) <= 32 or starts_at >= ends_at or ends_at <= time():
        raise Denied(
            "Название — до 32 символов. Окончание должно быть позже начала и текущего времени."
        )
    await require_admin(bot, chat, actor, "can_invite_users")
    async with db.transaction() as connection:
        request_id = (
            await execute(
                connection,
                """
            INSERT INTO campaign_requests(chat_id,actor_id,message_id,created_at,status)
            VALUES(:chat,:actor,:message,:now,'pending') ON CONFLICT(actor_id,message_id) DO NOTHING RETURNING id
        """,
                chat=chat,
                actor=actor,
                message=message_id,
                now=int(time()),
            )
        ).scalar_one_or_none()
        if request_id is None:
            existing = await rows(
                connection,
                """
                SELECT r.campaign_id,l.link FROM campaign_requests r LEFT JOIN invite_links l ON l.campaign_id=r.campaign_id
                WHERE r.chat_id=:chat AND r.actor_id=:actor AND r.message_id=:message AND r.status='done'
                AND l.revoked_at IS NULL
            """,
                chat=chat,
                actor=actor,
                message=message_id,
            )
            if existing and existing[0]["link"]:
                return existing[0]["campaign_id"], existing[0]["link"]
            raise Denied(
                "Команда уже обработана. Проверьте кампании и ссылки в Telegram."
            )
    try:
        invite = await bot.create_chat_invite_link(chat, name=name, expire_date=ends_at)
    except (
        TelegramBadRequest,
        TelegramForbiddenError,
        TelegramMigrateToChat,
        TelegramNotFound,
        TelegramRetryAfter,
    ) as issue:
        await db.write(
            "UPDATE campaign_requests SET status='failed' WHERE id=:id", id=request_id
        )
        raise Denied(
            "Telegram отклонил создание ссылки. Проверьте права и параметры."
        ) from issue
    except (TelegramAPIError, ClientDecodeError, OSError, TimeoutError) as issue:
        await db.write(
            "UPDATE campaign_requests SET status='unknown' WHERE id=:id", id=request_id
        )
        raise Denied(
            "Telegram не подтвердил создание ссылки. Проверьте ссылки чата перед новой попыткой."
        ) from issue
    try:
        async with db.transaction() as connection:
            campaign_id = (
                await execute(
                    connection,
                    """
                INSERT INTO advertising_campaigns(chat_id,name,starts_at,ends_at,expected_growth)
                VALUES(:chat,:name,:start,:end,:expected) RETURNING id
            """,
                    chat=chat,
                    name=name,
                    start=starts_at,
                    end=ends_at,
                    expected=expected,
                )
            ).scalar_one()
            await execute(
                connection,
                """
                INSERT INTO invite_links(campaign_id,link,link_hash) VALUES(:id,:link,:hash)
            """,
                id=campaign_id,
                link=invite.invite_link,
                hash=hash_value(invite.invite_link),
            )
            await execute(
                connection,
                """
                UPDATE campaign_requests SET status='done',campaign_id=:campaign WHERE id=:id
            """,
                id=request_id,
                campaign=campaign_id,
            )
    except Exception:
        with suppress(TelegramAPIError, ClientDecodeError, OSError, TimeoutError):
            await bot.revoke_chat_invite_link(chat, invite.invite_link)
        raise
    return campaign_id, invite.invite_link


async def campaigns(db: Database, chat: int) -> list[dict]:
    return await db.rows(
        """
        SELECT c.*,l.revoked_at,
         (SELECT count(*) FROM member_events e WHERE e.chat_id=c.chat_id AND e.kind='join'
          AND e.link_hash=l.link_hash AND e.happened_at BETWEEN c.starts_at AND c.ends_at) AS joins,
         (SELECT count(*) FROM member_events x WHERE x.chat_id=c.chat_id AND x.kind='leave'
          AND x.happened_at BETWEEN c.starts_at AND c.ends_at AND l.link_hash=(
              SELECT CASE WHEN e.kind='join' THEN e.link_hash END FROM member_events e
              WHERE e.chat_id=c.chat_id AND e.user_id=x.user_id AND e.kind IN ('join','leave')
              AND e.happened_at>=c.starts_at AND (e.happened_at,e.update_id)<(x.happened_at,x.update_id)
              ORDER BY e.happened_at DESC,e.update_id DESC LIMIT 1)) AS leaves,
         (SELECT count(*) FROM detected_incidents i WHERE i.chat_id=c.chat_id
          AND i.created_at BETWEEN c.starts_at AND c.ends_at) AS incidents
        FROM advertising_campaigns c LEFT JOIN invite_links l ON l.campaign_id=c.id
        WHERE c.chat_id=:chat ORDER BY c.id DESC LIMIT 10
    """,
        chat=chat,
    )


async def revoke_campaign(
    db: Database, bot, chat: int, actor: int, campaign_id: int
) -> None:
    await require_admin(bot, chat, actor, "can_invite_users")
    row = await db.one(
        """
        SELECT l.link FROM invite_links l JOIN advertising_campaigns c ON c.id=l.campaign_id
        WHERE c.chat_id=:chat AND c.id=:id AND l.revoked_at IS NULL
    """,
        chat=chat,
        id=campaign_id,
    )
    if not row:
        raise Denied("Активная ссылка бота для этой кампании не найдена.")
    await bot.revoke_chat_invite_link(chat, row["link"])
    await db.write(
        "UPDATE invite_links SET revoked_at=:now, link=NULL WHERE campaign_id=:id",
        id=campaign_id,
        now=int(time()),
    )
