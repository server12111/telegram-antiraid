from contextlib import closing
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types

from app.raid_operator import (
    OperatorError,
    collect_joins,
    export_candidates,
    open_journal,
    read_approved,
    remove_approved,
    save_audit,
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
