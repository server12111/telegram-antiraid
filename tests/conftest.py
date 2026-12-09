from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import config
from app.chats import connect_chat
from app.database import Database


def member(user: int, status: str = "member", bot: bool = False, rights: bool = True):
    return SimpleNamespace(
        status=status,
        user=SimpleNamespace(id=user, is_bot=bot),
        can_restrict_members=rights,
        can_invite_users=rights,
    )


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "persistent # % data"))
    return config.Settings(_env_file=None)


@pytest.fixture
def bot():
    bot = SimpleNamespace(
        id=999,
        get_chat_member=AsyncMock(),
        get_chat_member_count=AsyncMock(return_value=1000),
        ban_chat_member=AsyncMock(return_value=True),
        unban_chat_member=AsyncMock(return_value=True),
        send_message=AsyncMock(),
        approve_chat_join_request=AsyncMock(return_value=True),
    )

    async def get_member(_chat, user):
        if user in (1, 2, bot.id):
            return member(user, "administrator", bot=user == bot.id)
        return member(user)

    bot.get_chat_member.side_effect = get_member
    return bot


@pytest.fixture
async def db(settings, bot):
    settings.prepare_data_dir()
    instance = Database(settings.database_path)
    await instance.initialize()
    for chat, owner in ((-1001, 1), (-1002, 2)):
        await connect_chat(
            instance,
            bot,
            owner,
            SimpleNamespace(id=chat, type="supergroup", title=str(chat), username=None),
        )
    try:
        yield instance
    finally:
        await instance.close()
