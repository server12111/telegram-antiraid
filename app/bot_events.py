from aiogram import Bot, F, Router
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
)
from aiogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    ChatMemberUpdated,
    Message,
    Update,
)

from app.challenges import challenge_request, verify_request
from app.chats import (
    ADMINS,
    Denied,
    connect_chat,
    deactivate_chat,
    invalidate_chat_reviews,
    member_present,
)
from app.config import Settings
from app.database import Database
from app.detection import blocked_host
from app.live import LiveProtection, MemberEvent
from app.telegram_ui import screen


def event_router() -> Router:
    router = Router(name="live-events")

    @router.my_chat_member()
    async def bot_membership(event: ChatMemberUpdated, bot: Bot, db: Database):
        if event.chat.type == "private":
            return
        if event.new_chat_member.status not in ADMINS:
            await deactivate_chat(db, event.chat.id)
            return
        if getattr(
            event.old_chat_member, "can_restrict_members", False
        ) and not getattr(event.new_chat_member, "can_restrict_members", False):
            async with db.transaction() as connection:
                await invalidate_chat_reviews(connection, event.chat.id)
            return
        if event.from_user.is_bot or event.old_chat_member.status in ADMINS:
            return
        try:
            await connect_chat(
                db,
                bot,
                event.from_user.id,
                event.chat,
                event_at=int(event.date.timestamp()),
            )
            await bot.send_message(
                event.from_user.id,
                **screen(
                    "yes",
                    "Чат подключён",
                    "Откройте /start, чтобы перейти к настройкам защиты и DeepScan.",
                ).as_kwargs(),
            )
        except (Denied, TelegramForbiddenError, TelegramBadRequest):
            return

    @router.chat_member()
    async def membership(
        event: ChatMemberUpdated, event_update: Update, live: LiveProtection
    ):
        before = member_present(event.old_chat_member)
        after = member_present(event.new_chat_member)
        kind = "status" if before == after else "join" if after else "leave"
        source = "invite" if event.invite_link else None
        if event.via_join_request:
            source = "request"
        elif event.via_chat_folder_invite_link:
            source = "folder"
        user = event.new_chat_member.user
        await live.record(
            MemberEvent(
                event.chat.id,
                user.id,
                event_update.update_id,
                int(event.date.timestamp()),
                kind,
                event.new_chat_member.status,
                user.is_bot,
                source,
                event.invite_link.invite_link if event.invite_link else None,
            )
        )

    @router.chat_join_request()
    async def join_request(
        event: ChatJoinRequest, event_update: Update, live: LiveProtection, bot: Bot
    ):
        await live.record(
            MemberEvent(
                event.chat.id,
                event.from_user.id,
                event_update.update_id,
                int(event.date.timestamp()),
                "request",
                "requested",
                event.from_user.is_bot,
                "request",
                event.invite_link.invite_link if event.invite_link else None,
            )
        )
        await challenge_request(live.db, bot, event, event_update.update_id)

    @router.callback_query(F.data.startswith("verify:"))
    async def applicant_confirmation(query: CallbackQuery, db: Database):
        verified = await verify_request(
            db, query.data.removeprefix("verify:"), query.from_user.id
        )
        await query.answer(
            "Подтверждение сохранено. Заявку рассмотрит администратор."
            if verified
            else "Проверка уже обработана или её срок истёк.",
            show_alert=True,
        )

    @router.message(F.migrate_to_chat_id | F.migrate_from_chat_id)
    async def group_migrated(message: Message, db: Database):
        await deactivate_chat(db, message.migrate_from_chat_id or message.chat.id)

    @router.message(
        F.chat.type.in_({"group", "supergroup"}), F.from_user, ~F.sender_chat
    )
    async def group_message(
        message: Message,
        event_update: Update,
        live: LiveProtection,
        settings: Settings,
    ):
        user = message.from_user
        content = message.text or message.caption
        if (
            user.is_bot
            or message.forward_origin is not None
            or message.is_automatic_forward
            or not content
            or len(content.strip()) < 12
            or content.startswith("/")
        ):
            return
        at = int(message.date.timestamp())
        host = None
        if settings.blocked_domains:
            entities = message.entities if message.text else message.caption_entities
            for entity in entities or []:
                if entity.type not in {"url", "text_link"}:
                    continue
                try:
                    url = entity.url or entity.extract_from(content)
                except UnicodeError:
                    continue
                host = blocked_host(url, settings.blocked_domains)
                if host:
                    break
        await live.behavior(
            message.chat.id,
            user.id,
            event_update.update_id,
            at,
            content,
            host,
            message_id=message.message_id,
        )

    @router.edited_message(F.chat.type.in_({"group", "supergroup"}))
    async def invalidate_edited_evidence(message: Message, db: Database):
        await db.write(
            """
            UPDATE risk_assessments SET action='stale' WHERE chat_id=:chat
            AND source_message_id=:message AND action='review'
        """,
            chat=message.chat.id,
            message=message.message_id,
        )

    return router
