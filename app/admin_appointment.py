from secrets import randbelow, token_urlsafe
from time import time

from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

from app.chats import ADMINS, Denied, require_admin
from app.database import Database, execute

APPOINTMENT_SECONDS = 180


async def get_member(bot, chat: int, user: int):
    try:
        result = await bot.get_chat_member(chat, user)
    except (TelegramAPIError, ClientDecodeError, OSError) as issue:
        raise Denied("Telegram не подтвердил членство или права.") from issue
    if result.user.id != user:
        raise Denied("Telegram вернул данные другого участника.")
    return result


async def require_actor(bot, chat: int, actor: int):
    try:
        return await require_admin(bot, chat, actor)
    except (TelegramAPIError, ClientDecodeError, OSError) as issue:
        raise Denied("Telegram не подтвердил права администратора.") from issue


async def check_granting_rights(bot, chat: int, actor: int) -> None:
    owner = await require_actor(bot, chat, actor)
    if owner.status != "creator" and not (
        getattr(owner, "can_promote_members", False)
        and getattr(owner, "can_restrict_members", False)
    ):
        raise Denied("Нужны права назначать администраторов и исключать подписчиков.")
    member = await get_member(bot, chat, bot.id)
    if member.status not in ADMINS or not member.user.is_bot:
        raise Denied("Добавьте бота администратором канала.")
    if not (
        getattr(member, "can_promote_members", False)
        and getattr(member, "can_restrict_members", False)
    ):
        raise Denied(
            "В Telegram откройте канал → Администраторы → РейдДозор. "
            "Включите для бота добавление администраторов и блокировку подписчиков."
        )


async def start_appointment(db: Database, bot, chat: int, actor: int) -> int:
    if not await db.one(
        "SELECT id FROM chats WHERE id=:chat AND kind='channel' AND active=1", chat=chat
    ):
        raise Denied("Назначение доступно в подключённом канале.")
    await require_actor(bot, chat, actor)
    request_id = randbelow(2**31 - 1) + 1
    await db.write(
        """
        INSERT INTO admin_appointments(actor_id,chat_id,request_id,token,expires_at)
        VALUES(:actor,:chat,:request,:token,:expires)
        ON CONFLICT(actor_id) DO UPDATE SET chat_id=excluded.chat_id,
        request_id=excluded.request_id, token=excluded.token, target_id=NULL,
        expires_at=excluded.expires_at, consumed_at=NULL
        """,
        actor=actor,
        chat=chat,
        request=request_id,
        token=token_urlsafe(18),
        expires=int(time()) + APPOINTMENT_SECONDS,
    )
    return request_id


async def prepare_appointment(
    db: Database, bot, actor: int, request_id: int, target: int
) -> dict:
    state = await db.one(
        """
        SELECT p.chat_id,p.token,c.title FROM admin_appointments p JOIN chats c ON c.id=p.chat_id
        WHERE p.actor_id=:actor AND p.request_id=:request AND p.target_id IS NULL
        AND p.expires_at>:now AND p.consumed_at IS NULL AND c.kind='channel' AND c.active=1
        """,
        actor=actor,
        request=request_id,
        now=int(time()),
    )
    if not state:
        raise Denied("Выбор устарел. Снова откройте карточку канала.")
    await require_actor(bot, state["chat_id"], actor)
    member = await get_member(bot, state["chat_id"], target)
    if not member.user.is_bot and (
        member.status == "creator"
        or member.status == "administrator"
        and getattr(member, "can_restrict_members", False)
    ):
        return {**state, "already_ready": True}
    if member.status != "member" or member.user.is_bot:
        raise Denied(
            "Выберите обычного подписчика канала. Права действующих администраторов меняются в Telegram."
        )
    await check_granting_rights(bot, state["chat_id"], actor)
    changed = await db.write(
        """
        UPDATE admin_appointments SET target_id=:target
        WHERE actor_id=:actor AND token=:token AND target_id IS NULL AND consumed_at IS NULL AND expires_at>:now
        """,
        target=target,
        actor=actor,
        token=state["token"],
        now=int(time()),
    )
    if not changed:
        raise Denied("Выбор устарел. Откройте его снова.")
    name = " ".join(
        filter(
            None,
            (
                getattr(member.user, "first_name", None),
                getattr(member.user, "last_name", None),
            ),
        )
    )
    name = "".join(character for character in name if character.isprintable()).strip()[
        :80
    ]
    return {**state, "target": target, "name": name}


async def cancel_appointment(db: Database, chat: int, actor: int, token: str) -> None:
    await db.write(
        "UPDATE admin_appointments SET consumed_at=:now WHERE chat_id=:chat AND actor_id=:actor AND token=:token AND consumed_at IS NULL",
        now=int(time()),
        chat=chat,
        actor=actor,
        token=token,
    )


async def appoint_admin(db: Database, bot, chat: int, actor: int, token: str) -> str:
    intent = await db.one(
        """
        SELECT p.target_id FROM admin_appointments p JOIN chats c ON c.id=p.chat_id
        WHERE p.chat_id=:chat AND p.actor_id=:actor AND p.token=:token AND p.target_id IS NOT NULL
        AND p.expires_at>:now AND p.consumed_at IS NULL AND c.kind='channel' AND c.active=1
        """,
        chat=chat,
        actor=actor,
        token=token,
        now=int(time()),
    )
    if not intent:
        raise Denied("Подтверждение истекло, отменено или уже использовано.")
    target = intent["target_id"]
    await check_granting_rights(bot, chat, actor)
    member = await get_member(bot, chat, target)
    if member.status != "member" or member.user.is_bot:
        await cancel_appointment(db, chat, actor, token)
        raise Denied("Роль участника изменилась. Назначение отменено.")
    now = int(time())
    async with db.transaction() as connection:
        consumed = await execute(
            connection,
            """
            UPDATE admin_appointments SET consumed_at=:now WHERE actor_id=:actor AND chat_id=:chat
            AND token=:token AND consumed_at IS NULL AND expires_at>:now
            AND EXISTS(SELECT 1 FROM chats WHERE id=:chat AND active=1 AND kind='channel')
            """,
            actor=actor,
            chat=chat,
            token=token,
            now=now,
        )
        if not consumed.rowcount:
            raise Denied("Подтверждение истекло, отменено или уже использовано.")
        audit = await execute(
            connection,
            "INSERT INTO audit_logs(chat_id,actor_id,action,created_at) VALUES(:chat,:actor,:action,:now) RETURNING id",
            chat=chat,
            actor=actor,
            action=f"Назначение администратора {target} · результат неизвестен",
            now=now,
        )
        audit_id = audit.scalar_one()
    try:
        granted = await bot.promote_chat_member(
            chat,
            target,
            can_manage_chat=True,
            can_restrict_members=True,
        )
    except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
        granted = False
    except (TelegramAPIError, ClientDecodeError, OSError):
        return (
            "Результат неизвестен. Проверьте права участника в Telegram перед повтором."
        )
    status = "назначен" if granted else "запрос отклонён"
    await db.write(
        "UPDATE audit_logs SET action=:action WHERE id=:audit",
        action=f"Назначение администратора {target} · {status}",
        audit=audit_id,
    )
    return (
        "Администратор назначен. Ему доступно исключение подписчиков."
        if granted
        else "Telegram отклонил назначение. Проверьте права канала."
    )
