from secrets import token_urlsafe
from time import time

from aiogram.exceptions import ClientDecodeError, TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.chats import Denied, require_admin
from app.database import Database, execute


async def challenge_request(db: Database, bot, event, update_id: int) -> None:
    now = int(time())
    created = int(event.date.timestamp())
    expires = created + 300
    await db.write(
        """
        UPDATE join_challenges SET status='stale' WHERE chat_id=:chat AND user_id=:user
        AND (created_at,update_id)<(:created,:update) AND status IN ('queued','sent','verified')
    """,
        chat=event.chat.id,
        user=event.from_user.id,
        created=created,
        update=update_id,
    )
    if expires - now < 15 or event.from_user.is_bot:
        return
    token = token_urlsafe(18)
    inserted = await db.write(
        """
        INSERT INTO join_challenges(chat_id,user_id,update_id,token,status,created_at,expires_at)
        SELECT c.id,:user,:update,:token,'queued',:created,:expires
        FROM chats c JOIN chat_settings s ON s.chat_id=c.id
        WHERE c.id=:chat AND c.active=1 AND s.paused=0 AND s.mode IN ('intelligent','emergency')
        AND EXISTS (SELECT 1 FROM moderation_actions m WHERE m.chat_id=c.id AND m.user_id=:user
            AND m.actor_id IS NOT NULL AND m.action IN ('ban','remove') AND m.status='done'
            AND m.action_key LIKE 'confirmed:%' AND m.created_at>=:recent
            AND NOT EXISTS (SELECT 1 FROM moderation_actions undo WHERE undo.chat_id=m.chat_id
               AND undo.user_id=m.user_id AND undo.action='unban' AND undo.status='done' AND undo.id>m.id))
        AND NOT EXISTS (SELECT 1 FROM whitelists w WHERE w.chat_id=c.id AND w.user_id=:user)
        AND NOT EXISTS (SELECT 1 FROM join_challenges j WHERE j.chat_id=c.id AND j.user_id=:user AND j.created_at>:recent)
        ON CONFLICT(chat_id,update_id) DO NOTHING
    """,
        chat=event.chat.id,
        user=event.from_user.id,
        update=update_id,
        token=token,
        created=created,
        expires=expires,
        recent=now - 86400,
    )
    if not inserted:
        return
    status = "sent"
    try:
        await bot.send_message(
            event.user_chat_id,
            f"Подтвердите заявку на вступление в «{event.chat.title}».",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="Подтвердить заявку", callback_data=f"verify:{token}"
                        ),
                    ]
                ]
            ),
        )
    except (TelegramAPIError, ClientDecodeError, OSError, TimeoutError):
        status = "unavailable"
    await db.write(
        "UPDATE join_challenges SET status=:status WHERE token=:token AND status='queued'",
        status=status,
        token=token,
    )


async def verify_request(db: Database, token: str, actor: int) -> bool:
    verified = await db.write(
        """
        UPDATE join_challenges SET status='verified' WHERE token=:token AND user_id=:user
        AND status IN ('queued','sent') AND expires_at>=:now
    """,
        token=token,
        user=actor,
        now=int(time()),
    )
    return bool(verified)


async def approve_request(db: Database, bot, chat: int, ident: int, actor: int) -> str:
    await require_admin(bot, chat, actor, "can_invite_users")
    async with db.transaction() as connection:
        entry = (
            await execute(
                connection,
                """
            UPDATE join_challenges SET status='approving' WHERE id=:id AND chat_id=:chat AND status='verified'
            AND expires_at>:now AND EXISTS (SELECT 1 FROM chats WHERE id=:chat AND active=1)
            AND NOT EXISTS (SELECT 1 FROM member_events e WHERE e.chat_id=:chat AND e.user_id=join_challenges.user_id
                AND e.kind IN ('join','leave','request') AND (e.happened_at,e.update_id)>(join_challenges.created_at,join_challenges.update_id))
            RETURNING user_id
        """,
                id=ident,
                chat=chat,
                now=int(time()),
            )
        ).scalar_one_or_none()
        if entry is None:
            raise Denied(
                "Заявка истекла, изменилась или уже обработана. Проверьте её в Telegram."
            )
    status = "unknown"
    try:
        if await bot.approve_chat_join_request(chat, entry):
            status = "approved"
    except (TelegramAPIError, ClientDecodeError, OSError, TimeoutError):
        pass
    finally:
        await db.write(
            "UPDATE join_challenges SET status=:status WHERE id=:id",
            status=status,
            id=ident,
        )
    return (
        "Заявка принята."
        if status == "approved"
        else "Проверьте статус заявки в Telegram."
    )
