import asyncio
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import BanChatMember, GetChatMember
from pydantic import SecretStr

from app import __main__ as application
from app.bot_ui import navigate
from app.challenges import approve_request, challenge_request, verify_request
from app.chats import Denied, connect_chat, deactivate_chat
from app.live import LiveProtection, MemberEvent
from app.moderation import REMOVAL_SECONDS, Moderation
from app.runtime import TelegramRateLimit, notify
from app.scans import start_scan


async def record_review(db, *, user=8, update=1, domain="bad.example", at=None):
    await LiveProtection(db, (60,)).behavior(
        -1001,
        user,
        update,
        int(time()) if at is None else at,
        "A link from a conversation",
        domain,
        message_id=100 + update,
    )
    record = await db.one(
        "SELECT id FROM risk_assessments WHERE chat_id=-1001 AND update_id=:update",
        update=update,
    )
    return record["id"]


@pytest.fixture
async def moderation(db, bot, settings):
    await db.write("UPDATE chat_settings SET mode='safe' WHERE chat_id=-1001")
    settings.blocked_domains = {"bad.example"}
    return Moderation(db, bot, settings)


@pytest.mark.parametrize(
    "reason",
    [
        "monitoring",
        "emergency",
        "paused",
        "whitelist",
        "edited",
        "dismissed",
        "rejoined",
        "domain removed",
        "disconnected",
    ],
)
async def test_current_state_blocks_confirmed_actions(
    db, bot, settings, moderation, reason
):
    review = await record_review(db)
    intent = await moderation.prepare(-1001, 1, "ban", review_id=review)
    if reason in {"monitoring", "emergency"}:
        await db.write(
            "UPDATE chat_settings SET mode=:mode WHERE chat_id=-1001", mode=reason
        )
    elif reason == "paused":
        await db.write("UPDATE chat_settings SET paused=1 WHERE chat_id=-1001")
    elif reason == "whitelist":
        await db.write("INSERT INTO whitelists VALUES(-1001,8)")
    elif reason in {"edited", "dismissed"}:
        await db.write(
            "UPDATE risk_assessments SET action=:state WHERE id=:id",
            state="stale" if reason == "edited" else "dismissed",
            id=review,
        )
    elif reason == "rejoined":
        await LiveProtection(db, (60,)).record(
            MemberEvent(-1001, 8, 3, int(time()) + 1, "join", "member", False)
        )
    elif reason == "domain removed":
        settings.blocked_domains = set()
    else:
        await db.write("UPDATE chats SET active=0 WHERE id=-1001")
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, intent["token"])
    with pytest.raises(Denied, match="использовано"):
        await moderation.perform(-1001, 1, intent["token"])
    bot.ban_chat_member.assert_not_awaited()


@pytest.mark.parametrize(
    "status", ["creator", "administrator", "left", "kicked", "bot", "wrong id"]
)
async def test_current_target_identity_and_status_are_checked(
    db, bot, moderation, status
):
    review = await record_review(db)
    intent = await moderation.prepare(-1001, 1, "remove", review_id=review)
    prior = bot.get_chat_member.side_effect

    async def lookup(chat, user):
        if user != 8:
            return await prior(chat, user)
        return SimpleNamespace(
            status="member" if status in {"bot", "wrong id"} else status,
            user=SimpleNamespace(
                id=9 if status == "wrong id" else user, is_bot=status == "bot"
            ),
        )

    bot.get_chat_member.side_effect = lookup
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, intent["token"])
    bot.ban_chat_member.assert_not_awaited()
    bot.unban_chat_member.assert_not_awaited()


@pytest.mark.parametrize("member", [1, 999, 8])
async def test_permission_and_lookup_failures_stop_without_a_mutation(
    db, bot, moderation, member
):
    review = await record_review(db)
    intent = await moderation.prepare(-1001, 1, "ban", review_id=review)
    prior = bot.get_chat_member.side_effect

    async def lookup(chat, user):
        if user == member:
            if member == 8:
                raise TelegramNetworkError(
                    GetChatMember(chat_id=chat, user_id=user), "timeout"
                )
            role = await prior(chat, user)
            role.can_restrict_members = False
            return role
        return await prior(chat, user)

    bot.get_chat_member.side_effect = lookup
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, intent["token"])
    bot.ban_chat_member.assert_not_awaited()
    assert await db.rows("SELECT id FROM moderation_actions") == []


async def test_same_review_cannot_be_confirmed_by_two_admins(db, bot, moderation):
    review = await record_review(db)
    first = await moderation.prepare(-1001, 1, "ban", review_id=review)
    second = await moderation.prepare(-1001, 2, "ban", review_id=review)
    results = await asyncio.gather(
        *(
            moderation.perform(-1001, actor, intent["token"])
            for actor, intent in ((1, first), (2, second), (1, first))
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, str) for result in results) == 1
    assert sum(isinstance(result, Denied) for result in results) == 2
    bot.ban_chat_member.assert_awaited_once_with(-1001, 8, revoke_messages=False)


@pytest.mark.parametrize(
    "outcome", ["confirmed", "label removed", "whitelisted", "avatar"]
)
async def test_scan_removal_rechecks_current_evidence(db, bot, moderation, outcome):
    now = int(time())
    job = await start_scan(db, -1001, 1)
    await db.write("UPDATE scan_jobs SET status='done',finished_at=:now", now=now)
    reasons = (
        '["Метки Telegram: FAKE"]' if outcome != "avatar" else '["Сходство аватарок"]'
    )
    await db.write(
        """
        INSERT INTO scan_members(job_id,user_id,joined_at,deleted,is_bot,contacted_profile,assessment,reasons)
        VALUES(:job,8,:joined,0,0,1,'review',:reasons)
        """,
        job=job,
        joined=now - 100,
        reasons=reasons,
    )
    verify = AsyncMock(return_value=True)
    moderation.mtproto = SimpleNamespace(has_profile_flag=verify)
    if outcome == "avatar":
        with pytest.raises(Denied):
            await moderation.prepare(-1001, 1, "remove", scan_job_id=job, target=8)
        verify.assert_not_awaited()
        bot.ban_chat_member.assert_not_awaited()
        return

    if outcome == "confirmed":
        query = SimpleNamespace(
            data=f"profiles:-1001:{job}",
            from_user=SimpleNamespace(id=1),
            message=SimpleNamespace(edit_text=AsyncMock()),
        )
        await navigate(query, db, bot, moderation.settings, moderation)
        markup = query.message.edit_text.await_args.kwargs["reply_markup"]
        query.data = markup.inline_keyboard[0][0].callback_data
        await navigate(query, db, bot, moderation.settings, moderation)
        preview = query.message.edit_text.await_args.kwargs
        assert "DeepScan №" in preview["text"]
        query.data = preview["reply_markup"].inline_keyboard[0][0].callback_data
        token = query.data.rsplit(":", 1)[1]
    else:
        intent = await moderation.prepare(-1001, 1, "remove", scan_job_id=job, target=8)
        assert intent["scan_job_id"] == job
        token = intent["token"]
    bot.ban_chat_member.assert_not_awaited()
    if outcome == "label removed":
        verify.return_value = False
    if outcome == "whitelisted":
        await db.write("INSERT INTO whitelists VALUES(-1001,8)")
    if outcome != "confirmed":
        with pytest.raises(Denied):
            await moderation.perform(-1001, 1, token)
        bot.ban_chat_member.assert_not_awaited()
        return

    await navigate(query, db, bot, moderation.settings, moderation)
    bot.ban_chat_member.assert_awaited_once()
    assert bot.ban_chat_member.await_args.args == (-1001, 8)
    assert verify.await_count == 2
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, token)
    assert await db.one("SELECT status FROM moderation_actions") == {"status": "done"}


async def test_confirmation_is_bound_to_chat_actor_and_expiry(db, bot, moderation):
    review = await record_review(db)
    intent = await moderation.prepare(-1001, 1, "ban", review_id=review)
    for chat, actor in ((-1002, 1), (-1001, 2), (-1001, None)):
        with pytest.raises(Denied):
            await moderation.perform(chat, actor, intent["token"])
    await db.write(
        "UPDATE moderation_confirmations SET expires_at=:at", at=int(time()) - 1
    )
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, intent["token"])
    bot.ban_chat_member.assert_not_awaited()


async def test_new_confirmation_replaces_old_and_cancel_is_final(db, bot, moderation):
    review = await record_review(db)
    old = await moderation.prepare(-1001, 1, "ban", review_id=review)
    current = await moderation.prepare(-1001, 1, "remove", review_id=review)
    await moderation.cancel(-1001, 1, current["token"])
    for token in (old["token"], current["token"]):
        with pytest.raises(Denied):
            await moderation.perform(-1001, 1, token)
    bot.ban_chat_member.assert_not_awaited()


async def test_old_high_risk_records_and_stale_messages_do_not_allow_removal(
    db, bot, moderation
):
    old = await record_review(db, at=int(time()) - 90000)
    await db.write(
        """
        INSERT INTO risk_assessments(chat_id,user_id,update_id,created_at,account_risk,confidence,evidence,algorithm,action)
        VALUES(-1001,9,2,:at,100,'high','[]','rules-1','review')
    """,
        at=int(time()),
    )
    legacy = await db.one("SELECT id FROM risk_assessments WHERE user_id=9")
    for review in (old, legacy["id"], None):
        with pytest.raises(Denied):
            await moderation.prepare(-1001, 1, "ban", review_id=review)
    bot.ban_chat_member.assert_not_awaited()


async def test_timeout_is_not_retried_for_same_user_even_with_new_evidence(
    db, bot, moderation
):
    bot.ban_chat_member.side_effect = TelegramNetworkError(
        BanChatMember(chat_id=-1001, user_id=8), "timeout"
    )
    review = await record_review(db)
    intent = await moderation.prepare(-1001, 1, "ban", review_id=review)
    assert "Результат неизвестен" in await moderation.perform(-1001, 1, intent["token"])
    await db.write(
        """
        INSERT INTO moderation_actions(chat_id,user_id,actor_id,action,reason,action_key,status,created_at)
        VALUES(-1001,8,1,'unban','recovery','failed-recovery','failed',:at)
    """,
        at=int(time()),
    )
    retry = await record_review(db, update=2)
    second = await moderation.prepare(-1001, 1, "remove", review_id=retry)
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, second["token"])
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, intent["token"])
    assert await db.one("SELECT status FROM moderation_actions WHERE action='ban'") == {
        "status": "unknown"
    }
    bot.ban_chat_member.assert_awaited_once()


async def test_restart_invalidates_pending_confirmations_and_preserves_uncertain_actions(
    db, bot, settings, moderation, monkeypatch
):
    review = await record_review(db)
    intent = await moderation.prepare(-1001, 1, "ban", review_id=review)
    await db.write(
        """
        INSERT INTO moderation_actions(chat_id,user_id,actor_id,action,reason,action_key,status,created_at)
        VALUES(-1001,8,1,'ban','interrupted',:key,'pending',:at)
    """,
        key=f"confirmed:-1001:{review}",
        at=int(time()),
    )
    monkeypatch.setattr(application, "poll", AsyncMock())
    monkeypatch.setattr(application, "background", AsyncMock())
    settings.bot_token = SecretStr("999:test-token")
    await application.run(settings, check_storage=False)
    assert await db.one("SELECT status FROM moderation_actions") == {
        "status": "unknown"
    }
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, intent["token"])
    bot.ban_chat_member.assert_not_awaited()


async def test_temporarily_removing_uses_only_one_telegram_request(db, bot, moderation):
    review = await record_review(db)
    intent = await moderation.prepare(-1001, 1, "remove", review_id=review)
    await moderation.perform(-1001, 1, intent["token"])
    assert bot.ban_chat_member.await_args.args == (-1001, 8)
    assert (
        REMOVAL_SECONDS - 3
        <= bot.ban_chat_member.await_args.kwargs["until_date"] - time()
        <= REMOVAL_SECONDS
    )
    bot.unban_chat_member.assert_not_awaited()


async def test_temporary_ban_is_never_queued_behind_rate_limit():
    api = AsyncMock()
    middleware = TelegramRateLimit()
    middleware.resume_at = monotonic() + 600
    method = BanChatMember(chat_id=-1001, user_id=8, until_date=int(time()) + 300)
    with pytest.raises(TelegramRetryAfter):
        await middleware(api, None, method)
    middleware.resume_at = 0
    method.until_date = int(time()) + 20
    with pytest.raises(TelegramBadRequest):
        await middleware(api, None, method)
    api.assert_not_awaited()


async def test_unban_for_a_member_does_not_remove_anyone(db, bot, moderation):
    intent = await moderation.prepare(-1001, 1, "unban", target=8)
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, intent["token"])
    bot.unban_chat_member.assert_not_awaited()
    bot.ban_chat_member.assert_not_awaited()


async def test_unban_is_conditioned_on_actual_ban(db, bot, moderation):
    intent = await moderation.prepare(-1001, 1, "unban", target=8)
    prior = bot.get_chat_member.side_effect

    async def lookup(chat, user):
        result = await prior(chat, user)
        if user == 8:
            result.status = "kicked"
        return result

    bot.get_chat_member.side_effect = lookup
    await moderation.perform(-1001, 1, intent["token"])
    bot.unban_chat_member.assert_awaited_once_with(-1001, 8, only_if_banned=True)
    bot.ban_chat_member.assert_not_awaited()


async def test_notifications_check_current_permissions(db, bot):
    await db.write("""
        INSERT INTO notifications(chat_id,user_id,message,ref_kind,ref_id) VALUES(-1001,99,'incident','incident',1)
    """)
    assert await notify(db, bot)
    assert await db.one("SELECT status FROM notifications") == {"status": "unavailable"}
    bot.send_message.assert_not_awaited()


async def test_join_verification_requires_admin_review_and_is_tenant_scoped(
    db, bot, moderation
):
    now = int(time())
    await db.write("UPDATE chat_settings SET mode='intelligent' WHERE chat_id=-1001")
    review = await record_review(db)
    event = SimpleNamespace(
        date=SimpleNamespace(timestamp=lambda: now),
        user_chat_id=128,
        from_user=SimpleNamespace(id=8, is_bot=False),
        chat=SimpleNamespace(id=-1001, title="Group"),
    )
    await challenge_request(db, bot, event, 5)
    bot.send_message.assert_not_awaited()
    intent = await moderation.prepare(-1001, 1, "ban", review_id=review)
    await moderation.perform(-1001, 1, intent["token"])
    await challenge_request(db, bot, event, 6)
    await challenge_request(db, bot, event, 6)
    bot.send_message.assert_awaited_once()
    row = await db.one("SELECT id,token FROM join_challenges")
    assert not await verify_request(db, row["token"], 9)
    assert await verify_request(db, row["token"], 8)
    assert not await verify_request(db, row["token"], 8)
    with pytest.raises(Denied):
        await approve_request(db, bot, -1002, row["id"], 2)
    bot.approve_chat_join_request.assert_not_awaited()
    await approve_request(db, bot, -1001, row["id"], 1)
    bot.approve_chat_join_request.assert_awaited_once_with(-1001, 8)


async def test_reconnect_cannot_reactivate_old_moderation_evidence(db, bot, moderation):
    review = await record_review(db)
    job = await start_scan(db, -1001, 1)
    intent = await moderation.prepare(-1001, 1, "ban", review_id=review)
    await deactivate_chat(db, -1001)
    await connect_chat(
        db,
        bot,
        1,
        SimpleNamespace(
            id=-1001, type="supergroup", title="Reconnected", username=None
        ),
    )
    with pytest.raises(Denied):
        await moderation.perform(-1001, 1, intent["token"])
    with pytest.raises(Denied):
        await moderation.prepare(-1001, 1, "ban", review_id=review)
    assert await db.one("SELECT status FROM scan_jobs WHERE id=:job", job=job) == {
        "status": "paused"
    }
    bot.ban_chat_member.assert_not_awaited()


@pytest.mark.parametrize("expired", [False, True])
async def test_stale_or_replaced_join_request_is_never_approved(db, bot, expired):
    now = int(time())
    await db.write(
        """
        INSERT INTO join_challenges(chat_id,user_id,update_id,token,status,created_at,expires_at)
        VALUES(-1001,8,15,'old','verified',:now,:expires)
    """,
        now=now - 60,
        expires=now - 1 if expired else now + 60,
    )
    if not expired:
        event = SimpleNamespace(
            date=SimpleNamespace(timestamp=lambda: now),
            user_chat_id=128,
            from_user=SimpleNamespace(id=8, is_bot=False),
            chat=SimpleNamespace(id=-1001, title="Group"),
        )
        await challenge_request(db, bot, event, 16)
    row = await db.one("SELECT id,status FROM join_challenges")
    if not expired:
        assert row["status"] == "stale"
    with pytest.raises(Denied):
        await approve_request(db, bot, -1001, row["id"], 1)
    bot.approve_chat_join_request.assert_not_awaited()
