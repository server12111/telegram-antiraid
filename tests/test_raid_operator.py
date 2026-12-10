from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types
from telethon.errors import ChatAdminRequiredError

from app.raid_operator import (
    OperatorError,
    SubscriberSnapshot,
    collect_audit,
    collect_joins,
    collect_subscribers,
    export_candidates,
    open_journal,
    read_approved,
    remove_approved,
    save_audit,
    snapshot_coverage,
)

CHANNEL = -1000000000123
START = datetime(2026, 12, 9, 16, 40, tzinfo=UTC)
END = START + timedelta(minutes=10)


async def test_collect_joins_keeps_only_the_window_and_latest_join():
    async def events(*args, **kwargs):
        for stamp, user, action in (
            (END, 8, types.ChannelAdminLogEventActionParticipantJoin()),
            (
                END - timedelta(seconds=1),
                7,
                types.ChannelAdminLogEventActionParticipantJoin(),
            ),
            (START, 7, types.ChannelAdminLogEventActionParticipantJoin()),
            (
                START,
                1,
                types.ChannelAdminLogEventActionParticipantInvite(
                    types.ChannelParticipant(user_id=12, date=START),
                ),
            ),
            (START, 1, types.ChannelAdminLogEventActionParticipantLeave()),
            (
                START - timedelta(seconds=1),
                9,
                types.ChannelAdminLogEventActionParticipantJoin(),
            ),
        ):
            yield SimpleNamespace(date=stamp, user_id=user, action=action)

    joins = await collect_joins(
        SimpleNamespace(iter_admin_log=events), CHANNEL, START, END
    )
    assert joins == {
        7: (int(END.timestamp()) - 1, "direct"),
        12: (int(START.timestamp()), "added_by_admin"),
    }


async def test_snapshot_reads_pages_and_uses_the_channel_total():
    first = [
        types.ChannelParticipant(user_id=user, date=START) for user in range(1, 201)
    ]
    second = [first[-1], types.ChannelParticipant(user_id=201, date=END)]
    first[-1] = SimpleNamespace(user_id=200)
    offsets = []
    pages = iter((first, second, []))

    async def request(method):
        if isinstance(method, functions.channels.GetFullChannelRequest):
            return SimpleNamespace(full_chat=SimpleNamespace(participants_count=6235))
        assert isinstance(method, functions.channels.GetParticipantsRequest)
        offsets.append(method.offset)
        return types.channels.ChannelParticipants(
            count=200, participants=next(pages), chats=[], users=[]
        )

    snapshot = await collect_subscribers(
        AsyncMock(side_effect=request), types.InputPeerChannel(1, 2)
    )
    assert offsets == [0, 200, 202]
    assert snapshot.coverage() == {"visible": 201, "dated": 201, "total": 6235}


async def test_missing_admin_log_uses_visible_subscribers_without_approving_them(
    tmp_path, monkeypatch
):
    end = datetime.now(UTC) - timedelta(minutes=1)
    start = end - timedelta(hours=1)
    joined = int(start.timestamp()) + 12
    snapshot = SubscriberSnapshot(
        {7: joined, 8: int(start.timestamp()) - 60, 9: None}, 6235
    )
    log = AsyncMock(side_effect=ChatAdminRequiredError(request=None))
    subscribers = AsyncMock(return_value=snapshot)
    monkeypatch.setattr("app.raid_operator.collect_joins", log)
    monkeypatch.setattr("app.raid_operator.collect_subscribers", subscribers)
    members, coverage = await collect_audit(None, CHANNEL, start, end)
    assert members == {7: (joined, "participant_snapshot")} and coverage == snapshot
    log.assert_awaited_once()
    with closing(open_journal(tmp_path / "operator.sqlite3")) as database:
        audit = save_audit(database, 1, CHANNEL, start, end, members, coverage)
        assert snapshot_coverage(database, audit) == {
            "visible": 3,
            "dated": 2,
            "total": 6235,
        }
        report = tmp_path / "audit.csv"
        export_candidates(database, audit, report, coverage)
        rows = report.read_text(encoding="utf-8").splitlines()
        assert len(rows) == 4 and rows[3] == "9,,participant_snapshot_other,"
        with pytest.raises(OperatorError, match="нет участников"):
            read_approved(database, audit, report)
        report.write_text(
            "\n".join(rows[:2] + [rows[2] + "ошибочный выбор"]) + "\n", encoding="utf-8"
        )
        with pytest.raises(OperatorError, match="Проверьте ID"):
            read_approved(database, audit, report)


def test_export_has_no_approvals_and_rejects_users_from_outside_the_audit(tmp_path):
    with closing(open_journal(tmp_path / "operator.sqlite3")) as database:
        stamp = int(START.timestamp())
        audit = save_audit(database, 1, CHANNEL, START, END, {7: (stamp, "direct")})
        path = tmp_path / "report.csv"
        export_candidates(database, audit, path)
        with pytest.raises(OperatorError, match="нет участников"):
            read_approved(database, audit, path)

        contents = path.read_text(encoding="utf-8")
        path.write_text(
            contents.rstrip("\n") + "проверен администратором\n", encoding="utf-8"
        )
        assert read_approved(database, audit, path) == {7: "проверен администратором"}
        path.write_text(
            path.read_text(encoding="utf-8").replace("\n7,", "\n8,"), encoding="utf-8"
        )
        with pytest.raises(OperatorError, match="Проверьте ID"):
            read_approved(database, audit, path)


@pytest.mark.parametrize("replacement", [(60, "direct"), (0, "participant_snapshot")])
def test_approval_cannot_be_reused_after_join_or_source_changes(tmp_path, replacement):
    shifted, source = replacement
    with closing(open_journal(tmp_path / "operator.sqlite3")) as database:
        stamp = int(START.timestamp())
        old = save_audit(database, 1, CHANNEL, START, END, {7: (stamp, "direct")})
        current = save_audit(
            database, 1, CHANNEL, START, END, {7: (stamp + shifted, source)}
        )
        path = tmp_path / "approved.csv"
        export_candidates(database, old, path)
        text = path.read_text(encoding="utf-8").rstrip("\n") + "подтверждено\n"
        path.write_text(text, encoding="utf-8")
        assert read_approved(database, old, path) == {7: "подтверждено"}
        with pytest.raises(OperatorError, match="Дата вступления или источник"):
            read_approved(database, current, path)


@pytest.mark.parametrize(
    "state", ["match", "rejoined", "uncertain", "protected", "guard_error"]
)
async def test_removal_checks_the_join_and_does_not_repeat_previous_actions(
    tmp_path, state, monkeypatch
):
    peer = types.InputPeerUser(7, 88)
    channel = types.InputPeerChannel(123, 89)
    date = START if state != "rejoined" else END
    client = AsyncMock()
    client.get_input_entity.return_value = peer
    check_guard = state in {"protected", "guard_error"}
    if check_guard:
        monkeypatch.setattr(
            "app.raid_operator.guard_status",
            AsyncMock(
                return_value="protected" if state == "protected" else "unavailable"
            ),
        )

    async def request(method):
        if isinstance(method, functions.channels.GetParticipantRequest):
            return SimpleNamespace(
                participant=types.ChannelParticipant(user_id=7, date=date)
            )
        assert isinstance(method, functions.channels.EditBannedRequest)
        assert method.participant == peer and method.banned_rights.view_messages
        if state == "uncertain":
            raise TimeoutError

    client.side_effect = request
    with closing(open_journal(tmp_path / "operator.sqlite3")) as database:
        stamp = int(START.timestamp())
        audit_id = save_audit(database, 1, CHANNEL, START, END, {7: (stamp, "direct")})
        audit = database.execute(
            "SELECT * FROM audits WHERE id=?", (audit_id,)
        ).fetchone()
        selected = {7: "проверен администратором"}
        if state == "guard_error":
            with pytest.raises(OperatorError, match="Белый список"):
                await remove_approved(
                    client, database, channel, audit, selected, check_guard=True
                )
        elif state == "uncertain":
            with pytest.raises(TimeoutError):
                await remove_approved(client, database, channel, audit, selected)
        else:
            expected = int(state == "match")
            assert (
                await remove_approved(
                    client, database, channel, audit, selected, check_guard=check_guard
                )
                == expected
            )
        if state != "guard_error":
            assert (
                await remove_approved(
                    client, database, channel, audit, selected, check_guard=check_guard
                )
                == 0
            )
        changes = [
            call
            for call in client.await_args_list
            if isinstance(call.args[0], functions.channels.EditBannedRequest)
        ]
        assert len(changes) == int(state in {"match", "uncertain"})
