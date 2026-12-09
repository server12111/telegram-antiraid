from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberUpdated,
    Message,
    MessageOriginHiddenUser,
    Update,
    User,
)

from app.bot_events import event_router
from app.bot_ui import ui_router
from app.live import LiveProtection
from app.moderation import Moderation


async def test_real_dispatcher_routes_private_commands_and_membership(
    db, settings, monkeypatch
):
    send = AsyncMock()
    user = User(id=7, is_bot=False, first_name="Test")
    now = datetime.now(UTC)
    async with Bot("999:test-token") as bot:
        monkeypatch.setattr(bot.session, "make_request", send)
        dispatcher = Dispatcher(
            db=db,
            settings=settings,
            live=LiveProtection(db, (60,)),
            moderation=Moderation(db, bot, settings),
        )
        dispatcher.include_router(event_router())
        dispatcher.include_router(ui_router())
        assert {"chat_member", "my_chat_member", "chat_join_request"} <= set(
            dispatcher.resolve_used_update_types()
        )
        private = Message(
            message_id=10,
            date=now,
            from_user=user,
            chat=Chat(id=7, type="private"),
            text="/start",
        )
        await dispatcher.feed_update(bot, Update(update_id=1, message=private))
        send.assert_awaited_once()
        assert await db.one("SELECT id FROM users WHERE id=7") == {"id": 7}
        membership = ChatMemberUpdated(
            chat=Chat(id=-1001, type="supergroup"),
            from_user=user,
            date=now,
            old_chat_member=ChatMemberLeft(user=user),
            new_chat_member=ChatMemberMember(user=user),
        )
        await dispatcher.feed_update(bot, Update(update_id=2, chat_member=membership))
        assert await db.one(
            "SELECT kind,user_id FROM member_events WHERE chat_id=-1001"
        ) == {"kind": "join", "user_id": 7}


@pytest.mark.parametrize(
    "mode", ["safe", "intelligent", "monitoring", "advertising", "emergency"]
)
async def test_telegram_domain_mentions_stay_in_review(
    db, settings, bot, monkeypatch, mode
):
    monkeypatch.setattr(Bot, "ban_chat_member", bot.ban_chat_member)
    settings.blocked_domains = {"bad.example"}
    await db.write("UPDATE chat_settings SET mode=:mode WHERE chat_id=-1001", mode=mode)
    user = User(id=7, is_bot=False, first_name="Test")
    event = Message.model_validate(
        {
            "message_id": 42,
            "date": datetime.now(UTC),
            "chat": {"id": -1001, "type": "supergroup"},
            "from_user": user,
            "text": "👋 https://bad.example",
            "entities": [{"offset": 3, "length": 19, "type": "url"}],
        }
    )
    async with Bot("999:test-token") as real:
        dispatcher = Dispatcher(
            db=db,
            settings=settings,
            live=LiveProtection(db, (60,)),
            moderation=Moderation(db, real, settings),
        )
        dispatcher.include_router(event_router())
        await dispatcher.feed_update(real, Update(update_id=42, message=event))
        await dispatcher.feed_update(real, Update(update_id=42, message=event))
        assert await db.rows(
            "SELECT action,source_message_id,source_domain FROM risk_assessments"
        ) == [
            {
                "action": "review",
                "source_message_id": 42,
                "source_domain": "bad.example",
            },
        ]
        forwarded = event.model_copy(
            update={
                "message_id": 43,
                "forward_origin": MessageOriginHiddenUser(
                    date=datetime.now(UTC),
                    sender_user_name="Original sender",
                ),
            }
        )
        await dispatcher.feed_update(real, Update(update_id=43, message=forwarded))
        assert await db.one("SELECT count(*) AS count FROM risk_assessments") == {
            "count": 1
        }
        await dispatcher.feed_update(real, Update(update_id=44, edited_message=event))
    assert await db.one("SELECT action FROM risk_assessments") == {"action": "stale"}
    bot.ban_chat_member.assert_not_awaited()


async def test_private_callback_requires_preview_and_explicit_confirmation(
    db, settings, bot, monkeypatch
):
    monkeypatch.setattr(Bot, "get_chat_member", bot.get_chat_member)
    monkeypatch.setattr(Bot, "ban_chat_member", bot.ban_chat_member)
    settings.blocked_domains = {"bad.example"}
    await db.write("UPDATE chat_settings SET mode='safe' WHERE chat_id=-1001")
    live = LiveProtection(db, (60,))
    now = datetime.now(UTC)
    await live.behavior(
        -1001,
        7,
        10,
        int(now.timestamp()),
        "warning about bad.example",
        "bad.example",
        message_id=17,
    )
    entry = await db.one("SELECT id FROM risk_assessments")
    owner = User(id=1, is_bot=False, first_name="Admin")
    private = Message(
        message_id=10, date=now, chat=Chat(id=1, type="private"), text="Review"
    )
    mock_request = AsyncMock()
    async with Bot("999:test-token") as real:
        monkeypatch.setattr(real.session, "make_request", mock_request)
        dispatcher = Dispatcher(
            db=db,
            settings=settings,
            live=live,
            moderation=Moderation(db, real, settings),
        )
        dispatcher.include_router(event_router())
        dispatcher.include_router(ui_router())
        for update_id, action in ((50, "ban"), (51, "prepareban")):
            await dispatcher.feed_update(
                real,
                Update(
                    update_id=update_id,
                    callback_query=CallbackQuery(
                        id=str(update_id),
                        from_user=owner,
                        chat_instance="instance",
                        message=private,
                        data=f"{action}:-1001:{entry['id']}",
                    ),
                ),
            )
        bot.ban_chat_member.assert_not_awaited()
        old = mock_request.await_args_list[0].args[1]
        assert isinstance(old, AnswerCallbackQuery) and old.show_alert
        preview = next(
            call.args[1]
            for call in mock_request.await_args_list
            if isinstance(call.args[1], EditMessageText)
        )
        assert "Участник · 7" in preview.text
        payload = preview.reply_markup.inline_keyboard[0][0].callback_data
        for update_id in (52, 53):
            await dispatcher.feed_update(
                real,
                Update(
                    update_id=update_id,
                    callback_query=CallbackQuery(
                        id=str(update_id),
                        from_user=owner,
                        chat_instance="instance",
                        message=private,
                        data=payload,
                    ),
                ),
            )
    bot.ban_chat_member.assert_awaited_once_with(-1001, 7, revoke_messages=False)
