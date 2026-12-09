import asyncio
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import ClientDecodeError

from app.runtime import notify, poll


class EndPolling(Exception):
    pass


async def test_poll_confirms_updates_then_clears_offset_when_queue_is_empty():
    dispatcher = SimpleNamespace(
        feed_update=AsyncMock(), resolve_used_update_types=lambda: ["message"]
    )
    first = SimpleNamespace(update_id=90_000)
    later = SimpleNamespace(update_id=12)
    bot = SimpleNamespace(
        get_updates=AsyncMock(side_effect=[[first], [], [later], EndPolling()])
    )
    with pytest.raises(EndPolling):
        await poll(bot, dispatcher)
    assert [call.kwargs["offset"] for call in bot.get_updates.await_args_list] == [
        None,
        90_001,
        None,
        13,
    ]
    assert [call.args[1] for call in dispatcher.feed_update.await_args_list] == [
        first,
        later,
    ]


async def test_poll_retries_invalid_api_response_without_advancing_offset(monkeypatch):
    from app import runtime

    monkeypatch.setattr(runtime.asyncio, "sleep", AsyncMock())
    dispatcher = SimpleNamespace(
        feed_update=AsyncMock(), resolve_used_update_types=lambda: ["message"]
    )
    update = SimpleNamespace(update_id=1)
    bot = SimpleNamespace(
        get_updates=AsyncMock(
            side_effect=[
                ClientDecodeError("decode", ValueError(), {}),
                [update],
                EndPolling(),
            ]
        )
    )
    with pytest.raises(EndPolling):
        await poll(bot, dispatcher)
    assert [call.kwargs["offset"] for call in bot.get_updates.await_args_list] == [
        None,
        None,
        2,
    ]
    dispatcher.feed_update.assert_awaited_once_with(bot, update)
    asyncio.sleep.assert_awaited_once()


async def test_processing_can_continue_after_a_bad_notification_response(db, bot):
    await db.write("""
        INSERT INTO notifications(chat_id,user_id,message,ref_kind,ref_id) VALUES(-1001,1,'incident','incident',1)
    """)
    bot.send_message.side_effect = [ClientDecodeError("decode", ValueError(), {}), None]
    assert await notify(db, bot)
    result = await db.one("SELECT status,next_at FROM notifications")
    assert result["status"] == "pending" and result["next_at"] > time()
    assert not await notify(db, bot)
    await db.write("UPDATE notifications SET next_at=0")
    assert await notify(db, bot)
    assert await db.one("SELECT status FROM notifications") == {"status": "sent"}
