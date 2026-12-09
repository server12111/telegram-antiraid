import os
from datetime import UTC, datetime
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.bot_ui import ui_router
from app.chats import (
    Denied,
    cancel_disconnect,
    connect_chat,
    deactivate_chat,
    disconnect_chat,
    prepare_disconnect,
)
from app.moderation import Moderation
from app.runtime import cleanup
from app.scans import start_scan


@pytest.fixture
def owner_bot(bot):
    prior = bot.get_chat_member.side_effect

    async def lookup(chat, user):
        member = await prior(chat, user)
        if (chat, user) in {(-1001, 1), (-1002, 2)}:
            member.status = "creator"
        return member

    bot.get_chat_member.side_effect = lookup
    bot.leave_chat = AsyncMock(return_value=True)
    return bot


async def test_disconnect_purges_local_data_even_when_telegram_times_out(
    db, settings, owner_bot
):
    first = await start_scan(db, -1001, 1)
    second = await start_scan(db, -1002, 2)
    report = settings.reports_dir / f"scan-{first}.csv"
    other_report = settings.reports_dir / f"scan-{second}.csv"
    report.touch()
    other_report.touch()
    owner_bot.leave_chat.side_effect = TimeoutError()
    token = await prepare_disconnect(db, owner_bot, -1001, 1)

    result = await disconnect_chat(db, owner_bot, -1001, 1, token, settings.reports_dir)

    assert not result.left_chat and result.reports_removed
    assert not report.exists() and other_report.exists()
    assert await db.rows("SELECT id FROM chats") == [{"id": -1002}]
    assert await db.rows("SELECT id FROM scan_jobs") == [{"id": second}]
    assert await db.rows("PRAGMA foreign_key_check") == []

    group = SimpleNamespace(
        id=-1001, type="supergroup", title="Reconnected", username=None
    )
    with pytest.raises(Denied):
        await connect_chat(db, owner_bot, 1, group, event_at=int(time()) - 30)
    assert await db.rows("SELECT id FROM chats") == [{"id": -1002}]
    await connect_chat(db, owner_bot, 1, group)
    with pytest.raises(Denied):
        await disconnect_chat(db, owner_bot, -1001, 1, token, settings.reports_dir)
    owner_bot.leave_chat.assert_awaited_once_with(-1001)
    assert await db.rows("SELECT id FROM chats ORDER BY id") == [
        {"id": -1002},
        {"id": -1001},
    ]


async def test_disconnect_refuses_other_chats_actors_and_expired_confirmations(
    db, settings, owner_bot
):
    with pytest.raises(Denied):
        await prepare_disconnect(db, owner_bot, -1001, 2)
    first = await prepare_disconnect(db, owner_bot, -1001, 1)
    second = await prepare_disconnect(db, owner_bot, -1001, 1)
    for chat, actor, token in (
        (-1001, 1, first),
        (-1001, 2, second),
        (-1002, 2, second),
    ):
        with pytest.raises(Denied):
            await disconnect_chat(
                db, owner_bot, chat, actor, token, settings.reports_dir
            )
    await db.write("UPDATE chat_disconnect_confirmations SET expires_at=0")
    with pytest.raises(Denied):
        await disconnect_chat(db, owner_bot, -1001, 1, second, settings.reports_dir)
    owner_bot.leave_chat.assert_not_awaited()


async def test_cancellation_and_permission_loss_clear_disconnect_confirmation(
    db, settings, owner_bot
):
    token = await prepare_disconnect(db, owner_bot, -1001, 1)
    await cancel_disconnect(db, -1001, 1, token)
    with pytest.raises(Denied):
        await disconnect_chat(db, owner_bot, -1001, 1, token, settings.reports_dir)
    token = await prepare_disconnect(db, owner_bot, -1001, 1)
    await deactivate_chat(db, -1001)
    with pytest.raises(Denied):
        await disconnect_chat(db, owner_bot, -1001, 1, token, settings.reports_dir)
    owner_bot.leave_chat.assert_not_awaited()


async def test_busy_report_does_not_stop_disconnect_or_background_cleanup(
    db, settings, owner_bot, monkeypatch
):
    job = await start_scan(db, -1001, 1)
    report = settings.reports_dir / f"scan-{job}.csv"
    report.touch()
    os.utime(report, (time() - 100, time() - 100))
    token = await prepare_disconnect(db, owner_bot, -1001, 1)
    original_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == report:
            raise PermissionError
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        result = await disconnect_chat(
            db, owner_bot, -1001, 1, token, settings.reports_dir
        )
        assert result.left_chat and not result.reports_removed
        await cleanup(db, settings)
        assert report.exists()
    await cleanup(db, settings)
    assert not report.exists()


async def test_legacy_button_cannot_remove_chat_before_new_confirmation(
    db, settings, owner_bot, monkeypatch
):
    monkeypatch.setattr(Bot, "get_chat_member", owner_bot.get_chat_member)
    monkeypatch.setattr(Bot, "leave_chat", owner_bot.leave_chat)
    owner = User(id=1, is_bot=False, first_name="Owner")
    private = Message(
        message_id=10,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        text="Settings",
    )
    request = AsyncMock()
    async with Bot("999:test-token") as client:
        monkeypatch.setattr(client.session, "make_request", request)
        dispatcher = Dispatcher(
            db=db, settings=settings, moderation=Moderation(db, client, settings)
        )
        dispatcher.include_router(ui_router())

        async def press(update_id, data):
            await dispatcher.feed_update(
                client,
                Update(
                    update_id=update_id,
                    callback_query=CallbackQuery(
                        id=str(update_id),
                        from_user=owner,
                        chat_instance="private",
                        message=private,
                        data=data,
                    ),
                ),
            )

        await press(1, "purge:-1001")
        assert isinstance(request.await_args.args[1], AnswerCallbackQuery)
        owner_bot.leave_chat.assert_not_awaited()
        await press(2, "disconnect:-1001")
        assert await db.one("SELECT id FROM chats WHERE id=-1001") == {"id": -1001}
        preview = next(
            call.args[1]
            for call in request.await_args_list
            if isinstance(call.args[1], EditMessageText)
        )
        confirm = preview.reply_markup.inline_keyboard[0][0].callback_data
        await press(3, confirm)
        await press(4, confirm)
    assert await db.one("SELECT id FROM chats WHERE id=-1001") is None
    owner_bot.leave_chat.assert_awaited_once_with(-1001)
