import asyncio
from datetime import UTC, datetime, timedelta
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import CreateChatInviteLink

from app.campaigns import campaigns, create_campaign, revoke_campaign
from app.chats import Denied
from app.live import LiveProtection, MemberEvent


def campaign_dates(name):
    now = datetime.now(UTC)
    return [
        (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
        (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
        "100",
        name,
    ]


async def test_replayed_campaign_returns_the_same_link_and_respects_revocation(db, bot):
    link = "https://t.me/+test-campaign"
    bot.create_chat_invite_link = AsyncMock(
        return_value=SimpleNamespace(invite_link=link)
    )
    bot.revoke_chat_invite_link = AsyncMock()
    parts = campaign_dates("Campaign")
    result = await create_campaign(db, bot, -1001, 1, parts, message_id=3)
    assert await create_campaign(db, bot, -1001, 1, parts, message_id=3) == result
    await revoke_campaign(db, bot, -1001, 1, result[0])
    with pytest.raises(Denied):
        await create_campaign(db, bot, -1001, 1, parts, message_id=3)
    bot.create_chat_invite_link.assert_awaited_once()
    bot.revoke_chat_invite_link.assert_awaited_once_with(-1001, link)


async def test_in_flight_or_uncertain_campaign_is_never_sent_twice(db, bot):
    started = asyncio.Event()
    finish = asyncio.Event()

    async def create(*_args, **_kwargs):
        started.set()
        await finish.wait()
        raise TelegramNetworkError(CreateChatInviteLink(chat_id=-1001), "timeout")

    bot.create_chat_invite_link = AsyncMock(side_effect=create)
    parts = campaign_dates("Campaign")
    original = asyncio.create_task(
        create_campaign(db, bot, -1001, 1, parts, message_id=3)
    )
    await asyncio.wait_for(started.wait(), timeout=10)
    with pytest.raises(Denied):
        await create_campaign(db, bot, -1001, 1, parts, message_id=3)
    finish.set()
    with pytest.raises(Denied, match="не подтвердил"):
        await original
    with pytest.raises(Denied):
        await create_campaign(db, bot, -1001, 1, parts, message_id=3)
    assert await db.one("SELECT status FROM campaign_requests") == {"status": "unknown"}
    assert not await campaigns(db, -1001)
    bot.create_chat_invite_link.assert_awaited_once()


async def test_campaign_leaves_belong_to_most_recent_membership(db, bot):
    invite = ["https://t.me/+first", "https://t.me/+second"]
    bot.create_chat_invite_link = AsyncMock(
        side_effect=[SimpleNamespace(invite_link=link) for link in invite]
    )
    first, _ = await create_campaign(
        db, bot, -1001, 1, campaign_dates("First"), message_id=3
    )
    second, _ = await create_campaign(
        db, bot, -1001, 1, campaign_dates("Second"), message_id=4
    )
    live = LiveProtection(db, (60,))
    now = int(time())
    for index, link in enumerate([invite[0], invite[1], None], start=1):
        await live.record(
            MemberEvent(
                -1001, 8, index * 2, now, "join", "member", False, invite_link=link
            )
        )
        await live.record(
            MemberEvent(-1001, 8, index * 2 + 1, now, "leave", "left", False)
        )
    entries = {
        row["id"]: (row["joins"], row["leaves"]) for row in await campaigns(db, -1001)
    }
    assert entries == {first: (1, 1), second: (1, 1)}
