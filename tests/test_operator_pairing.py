import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.errors import SessionPasswordNeededError

from app import operator_pairing, operator_ui
from app.config import Settings

CHANNEL = -1000000000123


@pytest.fixture
def operator_settings():
    return Settings(
        _env_file=None,
        operator_account_id=1,
        operator_channel_id=CHANNEL,
    )


async def test_only_configured_owner_and_channel_can_pair(tmp_path, operator_settings):
    operator = operator_pairing.OwnerOperator(tmp_path, operator_settings)
    assert await operator.request(
        {"action": "start", "owner": 2, "channel": CHANNEL}
    ) == {"state": "denied"}
    assert await operator.request(
        {"action": "start", "owner": 1, "channel": -1000000000124}
    ) == {"state": "denied"}
    assert await operator.request(
        {"action": "status", "owner": 1, "channel": CHANNEL}
    ) == {"state": "none"}


@pytest.mark.parametrize("case", ["owner", "other", "2fa"])
async def test_pairing_saves_only_the_verified_owner(
    tmp_path, operator_settings, monkeypatch, case
):
    operator = operator_pairing.OwnerOperator(tmp_path, operator_settings)
    channel = object()
    verify = AsyncMock(return_value=channel)
    save = []
    monkeypatch.setattr(operator_pairing, "channel_access", verify)
    monkeypatch.setattr(
        operator_pairing, "save_owner_session", lambda *args: save.append(args)
    )
    client = SimpleNamespace(
        session=object(), log_out=AsyncMock(), disconnect=AsyncMock()
    )
    wait = AsyncMock(
        return_value=SimpleNamespace(id=1 if case == "owner" else 2, bot=False)
    )
    if case == "2fa":
        wait.side_effect = SessionPasswordNeededError(request=None)
    await operator.finish(client, SimpleNamespace(wait=wait))
    if case == "owner":
        verify.assert_awaited_once_with(client, CHANNEL, remove=True)
        assert save == [(tmp_path, client.session, channel)]
        assert operator.state == "ready"
    else:
        assert not save
        verify.assert_not_awaited()
        assert operator.state == ("wrong_account" if case == "other" else "two_factor")
    assert client.log_out.await_count == int(case == "other")
    client.disconnect.assert_awaited_once()


async def test_qr_sent_as_protected_photo_to_owner(operator_settings, monkeypatch):
    client = AsyncMock(
        return_value={"state": "waiting", "image": base64.b64encode(b"png").decode()}
    )
    monkeypatch.setattr(operator_ui, "send_request", client)
    channel = {"id": CHANNEL, "kind": "channel"}
    message = SimpleNamespace(answer_photo=AsyncMock())
    query = SimpleNamespace(message=message)
    await operator_ui.operator_menu(query, operator_settings, channel, 1, "opqr")
    args, kwargs = message.answer_photo.await_args
    assert args[0].data == b"png" and kwargs["protect_content"] is True
    client.assert_awaited_once_with("start", CHANNEL, 1)
