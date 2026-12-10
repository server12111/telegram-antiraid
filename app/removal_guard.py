import asyncio
import json
import logging
import os
from contextlib import suppress
from pathlib import Path

from app.database import Database
from app.moderation import REVIEW_MODES

SOCKET = Path("/run/antiraid-guard/whitelist.sock")
logger = logging.getLogger(__name__)


async def check_channel(
    db: Database, configured_chat: int, chat: int, user: int
) -> str:
    if (
        type(chat) is not int
        or chat != configured_chat
        or type(user) is not int
        or user <= 0
    ):
        return "unavailable"
    row = await db.one(
        """
        SELECT s.paused,s.mode, EXISTS(SELECT 1 FROM whitelists WHERE chat_id=c.id AND user_id=:user) AS protected
        FROM chats c JOIN chat_settings s ON s.chat_id=c.id
        WHERE c.id=:chat AND c.active=1 AND c.kind='channel'
        """,
        chat=chat,
        user=user,
    )
    if not row or row["paused"] or row["mode"] not in REVIEW_MODES:
        return "unavailable"
    return "protected" if row["protected"] else "allowed"


async def serve_guard(db: Database, configured_chat: int) -> None:
    import grp

    async def handle(reader, writer):
        try:
            try:
                async with asyncio.timeout(3):
                    request = json.loads(await reader.readline())
                    result = await check_channel(
                        db, configured_chat, request["chat"], request["user"]
                    )
            except (OSError, TypeError, KeyError, ValueError):
                result = "unavailable"
            with suppress(OSError):
                writer.write(result.encode() + b"\n")
                await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    try:
        group = grp.getgrnam("antiraid-operator")
        async with await asyncio.start_unix_server(
            handle, path=SOCKET, limit=1024
        ) as server:
            os.chown(SOCKET, -1, group.gr_gid)
            SOCKET.chmod(0o660)
            await server.serve_forever()
    except (KeyError, OSError) as issue:
        logger.error("Removal guard unavailable (%s)", type(issue).__name__)


async def guard_status(chat: int, user: int) -> str:
    try:
        async with asyncio.timeout(4):
            reader, writer = await asyncio.open_unix_connection(SOCKET, limit=128)
            try:
                writer.write(json.dumps({"chat": chat, "user": user}).encode() + b"\n")
                await writer.drain()
                status = (await reader.readline()).decode("ascii").strip()
                if status in {"allowed", "protected"}:
                    return status
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
    except (OSError, ValueError):
        pass
    return "unavailable"
