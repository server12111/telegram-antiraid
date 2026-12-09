from time import time

import pytest

from app.detection import (
    DAY,
    blocked_host,
    profile_assessment,
    traffic_signal,
)
from app.live import LiveProtection, MemberEvent


@pytest.mark.parametrize(
    "history,count,expected,alert",
    [
        ([1, 2, 0, 2, 1, 1, 2, 0], 3, 0, False),
        ([2] * 14, 80, 70, False),
        ([2] * 14, 18, 8, False),
        ([2] * 14, 80, 0, True),
        ([80] * 14, 180, 0, True),
        ([12] * 14, 260, 90, True),
        ([2] * 14, 30, 0, True),
        ([], 5, 0, False),
        ([], 30, 0, True),
    ],
)
def test_detection_scenarios(history, count, expected, alert):
    assert bool(traffic_signal(count, history, expected).risk) is alert


@pytest.mark.parametrize(
    "available,deleted,bot,scam,fake,result",
    [
        (False, False, False, False, False, "recheck"),
        (True, True, False, False, False, "deleted"),
        (True, False, True, False, False, "allow"),
        (True, False, False, False, False, "allow"),
        (True, False, False, False, True, "review"),
        (True, False, False, True, False, "review"),
    ],
)
def test_profile_decisions(available, deleted, bot, scam, fake, result):
    assessment = profile_assessment(
        available=available, deleted=deleted, bot=bot, scam=scam, fake=fake
    )
    assert assessment.action == result


@pytest.mark.parametrize(
    "url,match",
    [
        ("https://sub.bad.test/a", "sub.bad.test"),
        ("https://BAD.test./", "bad.test"),
        ("https://bad.test@safe.test/", None),
        ("https://notbad.test/", None),
        ("ftp://bad.test/a", None),
        ("https://[bad.test/", None),
        ("https://safe.test\\@bad.test", None),
        ("https://good.test@bad.test", None),
    ],
)
def test_domain_boundary(url, match):
    assert blocked_host(url, {"bad.test"}) == match


async def test_joins_deduplicate_update_order_and_notify(db):
    live = LiveProtection(db, (10, 60, 300))
    now = int(time())
    for index in range(25):
        event = MemberEvent(
            -1001, 100 + index, index + 1, now - 1, "join", "member", False
        )
        await live.record(event)
        await live.record(event)
    await live.record(MemberEvent(-1001, 100, 26, now, "leave", "left", False))
    await live.record(
        MemberEvent(-1001, 100, 27, now - 10, "status", "restricted", False)
    )
    await live.record(MemberEvent(-1001, 100, 28, now + 1, "join", "member", False))
    await live.record(MemberEvent(-1002, 100, 1, now, "request", "requested", False))
    assert await db.one(
        "SELECT count(*) AS n FROM member_events WHERE chat_id=-1001"
    ) == {"n": 28}
    assert await db.one(
        "SELECT status,joined_at FROM chat_members WHERE chat_id=-1001 AND user_id=100"
    ) == {
        "status": "member",
        "joined_at": now + 1,
    }
    assert await db.rows("SELECT kind,observed FROM detected_incidents") == [
        {"kind": "traffic", "observed": 25}
    ]
    assert await db.rows("SELECT user_id FROM notifications") == [{"user_id": 1}]


async def test_campaign_uses_expected_growth(db):
    now = int(time())
    await db.write(
        "UPDATE chats SET connected_at=:at WHERE id=-1001", at=now - 30 * DAY
    )
    await db.write(
        """
        INSERT INTO advertising_campaigns(chat_id,name,starts_at,ends_at,expected_growth)
        VALUES(-1001,'launch',:start,:end,100)
    """,
        start=now - 60,
        end=now + 60,
    )
    live = LiveProtection(db, (60,))
    for index in range(40):
        await live.record(
            MemberEvent(
                -1001, 100 + index, index + 1, now, "join", "member", False, None
            )
        )
    assert await db.rows("SELECT id FROM detected_incidents") == []


async def test_behavior_dedup_and_chat_isolation(db):
    live = LiveProtection(db, (60,))
    now = int(time())
    for index in range(3):
        result = await live.behavior(
            -1001, 100 + index, index + 1, now, "same content", None
        )
    assert result.score == 25
    assert not await live.behavior(-1001, 102, 3, now, "same content", None)
    assert not await live.behavior(-1002, 102, 3, now, "same content", None)
    assert await db.rows("SELECT account_risk,chat_id FROM risk_assessments") == [
        {"account_risk": 25, "chat_id": -1001}
    ]
