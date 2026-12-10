from datetime import UTC, datetime
from time import time
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    Message,
    SharedUser,
    Update,
    User,
    UsersShared,
)
from conftest import member

from app.admin_appointment import appoint_admin, prepare_appointment, start_appointment
from app.bot_ui import ui_router
from app.chats import Denied
from app.moderation import Moderation


@pytest.fixture
async def channel_bot(db, bot):
    await db.write("UPDATE chats SET kind='channel' WHERE id=-1001")
    rights = {1: True, bot.id: True}
    bot.promote_chat_member = AsyncMock(return_value=True)
    bot.get_chat_member.side_effect = lambda _, user: role(user)

    def role(user):
        result = member(
            user, "administrator" if user in rights else "member", user == bot.id
        )
        result.can_promote_members = rights.get(user, False)
        return result

    return rights


async def test_appointment_requires_bound_confirmation_and_grants_only_restriction(
    db, bot, channel_bot
):
    request = await start_appointment(db, bot, -1001, 1)
    with pytest.raises(Denied):
        await prepare_appointment(db, bot, 2, request, 8)
    confirmation = await prepare_appointment(db, bot, 1, request, 8)
    token = confirmation["token"]
    bot.promote_chat_member.assert_not_awaited()
    with pytest.raises(Denied):
        await appoint_admin(db, bot, -1002, 1, token)
    await appoint_admin(db, bot, -1001, 1, token)
    with pytest.raises(Denied):
        await appoint_admin(db, bot, -1001, 1, token)
    bot.promote_chat_member.assert_awaited_once_with(
        -1001, 8, can_manage_chat=True, can_restrict_members=True
    )
    assert (
        "назначен"
        in (await db.one("SELECT action FROM audit_logs ORDER BY id DESC LIMIT 1"))[
            "action"
        ]
    )


@pytest.mark.parametrize(
    "change", ["bot rights", "actor rights", "target is admin", "expired", "inactive"]
)
async def test_appointment_stops_if_current_state_no_longer_matches(
    db, bot, channel_bot, change
):
    request = await start_appointment(db, bot, -1001, 1)
    confirmation = await prepare_appointment(db, bot, 1, request, 8)
    if change == "bot rights":
        channel_bot[bot.id] = False
    elif change == "actor rights":
        channel_bot[1] = False
    elif change == "target is admin":
        channel_bot[8] = True
    elif change == "expired":
        await db.write("UPDATE admin_appointments SET expires_at=:now", now=int(time()))
    else:
        await db.write("UPDATE chats SET active=0 WHERE id=-1001")
    with pytest.raises(Denied):
        await appoint_admin(db, bot, -1001, 1, confirmation["token"])
    bot.promote_chat_member.assert_not_awaited()


async def test_existing_administrator_can_be_verified_without_promotion_rights(
    db, bot, channel_bot
):
    channel_bot[bot.id] = False
    channel_bot[8] = True
    request = await start_appointment(db, bot, -1001, 1)
    assert (await prepare_appointment(db, bot, 1, request, 8))["already_ready"]
    with pytest.raises(Denied, match="добавление администраторов"):
        await prepare_appointment(db, bot, 1, request, 9)
    bot.promote_chat_member.assert_not_awaited()


async def test_private_picker_routes_selection_and_confirmation(
    db, bot, settings, channel_bot, monkeypatch
):
    monkeypatch.setattr(Bot, "get_chat_member", bot.get_chat_member)
    monkeypatch.setattr(Bot, "promote_chat_member", bot.promote_chat_member)
    now = datetime.now(UTC)
    user = User(id=1, is_bot=False, first_name="Admin")
    chat = Chat(id=1, type="private")
    card = Message(message_id=1, date=now, chat=chat, text="Channel")
    request = AsyncMock(return_value=True)
    async with Bot("999:fixture") as real:
        monkeypatch.setattr(real.session, "make_request", request)
        dispatcher = Dispatcher(
            db=db, settings=settings, moderation=Moderation(db, real, settings)
        )
        dispatcher.include_router(ui_router())
        await dispatcher.feed_update(
            real,
            Update(
                update_id=1,
                callback_query=CallbackQuery(
                    id="1",
                    from_user=user,
                    chat_instance="private",
                    data="adminadd:-1001",
                    message=card,
                ),
            ),
        )
        picker = next(
            call.args[1]
            for call in request.await_args_list
            if isinstance(call.args[1], SendMessage)
        )
        request_id = picker.reply_markup.keyboard[0][0].request_users.request_id
        await dispatcher.feed_update(
            real,
            Update(
                update_id=2,
                message=Message(
                    message_id=2,
                    date=now,
                    chat=chat,
                    from_user=user,
                    users_shared=UsersShared(
                        request_id=request_id, users=[SharedUser(user_id=8)]
                    ),
                ),
            ),
        )
        preview = request.await_args.args[1]
        assert "Назначить администратора?" in preview.text
        bot.promote_chat_member.assert_not_awaited()
        payload = preview.reply_markup.inline_keyboard[0][0].callback_data
        await dispatcher.feed_update(
            real,
            Update(
                update_id=3,
                callback_query=CallbackQuery(
                    id="3",
                    from_user=user,
                    chat_instance="private",
                    data=payload,
                    message=card,
                ),
            ),
        )
    bot.promote_chat_member.assert_awaited_once_with(
        -1001, 8, can_manage_chat=True, can_restrict_members=True
    )
