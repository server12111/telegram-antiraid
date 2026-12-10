import asyncio
from dataclasses import replace
from io import BytesIO
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from pydantic import SecretStr
from telethon import types
from telethon.errors import FloodWaitError

from app.database import Database
from app.detection import profile_assessment
from app.images import fingerprint, similar
from app.mtproto import MTProto, ScanMember, ScanPage
from app.scans import ScanWorker, report, save_report, set_scan_state, start_scan


def scanned(user, joined=None, *, available=True, deleted=False):
    return ScanMember(
        user,
        joined,
        deleted,
        False,
        available,
        profile_assessment(available=available, deleted=deleted, bot=False),
    )


async def test_scan_is_resumable_and_page_members_are_unique(db, bot, settings):
    mtproto = SimpleNamespace(
        page=AsyncMock(
            side_effect=[
                ScanPage(
                    [scanned(31, deleted=True), scanned(32, available=False)], 2, False
                ),
                ScanPage([scanned(31), scanned(33, 160_000)], 2, True),
            ]
        )
    )
    job = await start_scan(db, -1001, 1)
    assert await start_scan(db, -1001, 1) == job
    assert await ScanWorker(db, bot, mtproto).step()
    assert await set_scan_state(db, -1001, job, 1, "pause")
    assert not await ScanWorker(db, bot, mtproto).step()
    await db.close()

    second = Database(settings.database_path)
    try:
        await second.initialize()
        assert not await set_scan_state(second, -1002, job, 2, "resume")
        assert await set_scan_state(second, -1001, job, 1, "resume")
        await second.write(
            "UPDATE scan_progress SET next_at=0 WHERE job_id=:id", id=job
        )
        assert await ScanWorker(second, bot, mtproto).step()
        mtproto.page.assert_awaited_with(-1001, "supergroup", None, 2)
        summary = await report(second, -1001, job)
        assert summary["status"] == "done"
        assert (
            summary["received"],
            summary["checked"],
            summary["deleted"],
            summary["known_dates"],
        ) == (3, 2, 1, 1)
        assert await report(second, -1002, job) is None
        exported = save_report(settings.reports_dir, summary)
        assert exported.parent == settings.data_dir / "reports"
        assert "Фактически удалено аудитом,0" in exported.read_text(
            encoding="utf-8-sig"
        )
        bot.ban_chat_member.assert_not_awaited()
    finally:
        await second.close()


async def test_flood_wait_is_preserved_for_other_jobs_after_restart(db, bot):
    mtproto = SimpleNamespace(
        page=AsyncMock(side_effect=FloodWaitError(None, capture=30))
    )
    job = await start_scan(db, -1001, 1)
    await start_scan(db, -1002, 2)
    assert await ScanWorker(db, bot, mtproto).step()
    assert not await ScanWorker(db, bot, mtproto).step()
    mtproto.page.assert_awaited_once()
    progress = await db.one(
        "SELECT next_at,page_offset FROM scan_progress WHERE job_id=:job", job=job
    )
    assert progress["page_offset"] == 0 and progress["next_at"] > time()


async def test_cancel_during_request_does_not_reanimate_job(db, bot):
    receiving = asyncio.Event()
    received = asyncio.Event()

    async def page(*_args):
        receiving.set()
        await received.wait()
        return ScanPage([scanned(31)], 1, True)

    job = await start_scan(db, -1001, 1)
    worker = ScanWorker(db, bot, SimpleNamespace(page=page))
    task = asyncio.create_task(worker.step())
    await asyncio.wait_for(receiving.wait(), timeout=10)
    assert await set_scan_state(db, -1001, job, 1, "cancel")
    received.set()
    await task
    summary = await report(db, -1001, job)
    assert (summary["status"], summary["received"]) == ("cancelled", 0)


async def test_lost_rights_pauses_without_reading_members(db, bot):
    await start_scan(db, -1001, 1)
    bot.get_chat_member.side_effect = None
    bot.get_chat_member.return_value = SimpleNamespace(status="member")
    mtproto = SimpleNamespace(page=AsyncMock())
    assert await ScanWorker(db, bot, mtproto).step()
    mtproto.page.assert_not_awaited()
    assert await db.one("SELECT status FROM scan_jobs") == {"status": "paused"}


def test_image_hashes_are_bounded_and_handle_bad_images():
    buffer = BytesIO()
    Image.new("RGB", (64, 64), "#348f33").save(buffer, format="PNG")
    mark = fingerprint(buffer.getvalue())
    assert len(mark.sha256) == 64 and len(mark.phash) == len(mark.dhash) == 16
    assert similar(mark, mark)
    assert fingerprint(b"not an image") is None
    assert fingerprint(b"x" * 262_145) is None


async def test_avatar_clusters_require_an_independent_traffic_signal(db, bot):
    buffer = BytesIO()
    Image.new("RGB", (32, 32), "#348f33").save(buffer, format="PNG")
    mark = fingerprint(buffer.getvalue())
    burst = [scanned(n, 12000) for n in range(100, 110)]
    background = [scanned(n, 100000 + n * 330) for n in range(200, 220)]
    for index in range(3):
        burst[index] = replace(burst[index], photo=mark)
        background[index] = replace(background[index], photo=mark)
    job = await start_scan(db, -1001, 1)
    source = SimpleNamespace(
        page=AsyncMock(return_value=ScanPage(burst + background, 30, True))
    )
    assert await ScanWorker(db, bot, source).step()
    summary = await report(db, -1001, job)
    assert (summary["clusters"], summary["review"], summary["photo_count"]) == (1, 3, 6)
    assert await db.rows(
        "SELECT user_id FROM scan_members WHERE assessment='review' ORDER BY user_id"
    ) == [{"user_id": user} for user in range(100, 103)]
    bot.ban_chat_member.assert_not_awaited()


@pytest.mark.parametrize("late_status", ["success", "timeout"])
async def test_old_scan_page_cannot_modify_a_restarted_scan(db, bot, late_status):
    before = asyncio.Event()
    release = asyncio.Event()
    fresh = asyncio.Event()
    finish = asyncio.Event()

    async def old_page(*_args):
        before.set()
        await release.wait()
        if late_status == "timeout":
            raise TimeoutError
        return ScanPage([scanned(101)], 1, True)

    async def fresh_page(*_args):
        fresh.set()
        await finish.wait()
        return ScanPage([scanned(102)], 1, True)

    job = await start_scan(db, -1001, 1)
    old = asyncio.create_task(
        ScanWorker(db, bot, SimpleNamespace(page=old_page)).step()
    )
    await asyncio.wait_for(before.wait(), timeout=10)
    assert await set_scan_state(db, -1001, job, 1, "pause")
    assert await set_scan_state(db, -1001, job, 1, "resume")
    resumed = asyncio.create_task(
        ScanWorker(db, bot, SimpleNamespace(page=fresh_page)).step()
    )
    await asyncio.wait_for(fresh.wait(), timeout=10)
    release.set()
    await old
    assert await db.one("SELECT page_offset,failures FROM scan_progress") == {
        "page_offset": 0,
        "failures": 0,
    }
    finish.set()
    await resumed
    assert await db.rows("SELECT user_id FROM scan_members") == [{"user_id": 102}]


async def test_mtproto_peer_must_match_the_bot_api_chat(settings):
    settings.api_id = 100
    settings.api_hash = SecretStr("fixture")
    settings.prepare_data_dir()
    mtproto = MTProto(settings, "999:fixture", 999)
    await mtproto.close()
    remote = AsyncMock()
    remote.is_connected = lambda: True
    remote.get_input_entity.return_value = types.InputPeerChannel(2, 123)
    mtproto.client = remote
    mtproto.verified_session = True
    with pytest.raises(ValueError, match="does not match"):
        await mtproto.page(-1000000000001, "supergroup", None, 0)
    remote.assert_not_awaited()


async def test_mtproto_restricted_members_and_unavailable_avatar_are_handled(settings):
    settings.api_id = 100
    settings.api_hash = SecretStr("fixture")
    settings.photo_samples_per_page = 2
    settings.prepare_data_dir()
    mtproto = MTProto(settings, "999:fixture", 999)
    await mtproto.close()
    remote = AsyncMock()
    remote.is_connected = lambda: True
    remote.get_input_entity.return_value = types.InputPeerChannel(1, 123)
    from datetime import UTC, datetime

    date = datetime.now(UTC)
    rights = types.ChatBannedRights(until_date=None)
    remote.return_value = types.channels.ChannelParticipants(
        count=1,
        participants=[
            types.ChannelParticipantBanned(
                types.PeerUser(8), 1, date, rights, left=False
            ),
            types.ChannelParticipantBanned(
                types.PeerUser(9), 1, date, rights, left=True
            ),
        ],
        chats=[],
        users=[
            types.User(8, photo=types.UserProfilePhoto(1, 2), scam=True, fake=True),
            types.User(9),
        ],
    )
    mtproto.client = remote
    mtproto.verified_session = True
    page = await mtproto.page(-1000000000001, "supergroup", None, 0)
    assert [user.user_id for user in page.members] == [8]
    assert page.consumed == 2 and page.members[0].photo is None
    assert page.members[0].assessment.action == "allow"
    remote.return_value = types.channels.ChannelParticipantsNotModified()
    with pytest.raises(ValueError, match="no participant page"):
        await mtproto.page(-1000000000001, "supergroup", None, 2)
