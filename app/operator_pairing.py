import asyncio
import base64
import json
import logging
import os
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import TemporaryDirectory

import qrcode
from filelock import FileLock, Timeout
from telethon import TelegramClient
from telethon.errors import RPCError, SessionPasswordNeededError
from telethon.sessions import MemorySession, SQLiteSession

from app.config import DATA_DIR, Settings
from app.raid_operator import (
    OWNER_READY,
    OWNER_SESSION,
    OperatorError,
    channel_access,
    collect_joins,
    export_candidates,
    open_journal,
    save_audit,
)

SOCKET = Path("/run/antiraid-operator/owner.sock")
MAX_RESPONSE = 1_048_576


def encode_qr(url: str) -> str:
    output = BytesIO()
    qrcode.make(url).save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("ascii")


def save_owner_session(directory: Path, memory, channel) -> None:
    with TemporaryDirectory(dir=directory) as stage:
        candidate = Path(stage) / OWNER_SESSION
        persistent = SQLiteSession(str(candidate))
        try:
            persistent.set_dc(memory.dc_id, memory.server_address, memory.port)
            persistent.auth_key = memory.auth_key
            persistent.process_entities([channel])
            persistent.save()
        finally:
            persistent.close()
        candidate.replace(directory / OWNER_SESSION)
        (directory / OWNER_READY).touch(mode=0o600)


class OwnerOperator:
    def __init__(self, directory: Path, settings: Settings):
        self.directory = directory
        self.settings = settings
        self.lock = asyncio.Lock()
        self.attempt: asyncio.Task | None = None
        self.state = "ready" if self.session_available() else "none"

    def session_available(self) -> bool:
        return (self.directory / OWNER_SESSION).is_file() and (
            self.directory / OWNER_READY
        ).is_file()

    def client(self, session):
        return TelegramClient(
            session,
            self.settings.api_id,
            self.settings.api_hash.get_secret_value(),
            device_model="РейдДозор — аудит канала",
            request_retries=0,
            connection_retries=0,
            flood_sleep_threshold=0,
        )

    async def finish(self, client, login) -> None:
        accepted = False
        self.state = "waiting"
        try:
            account = await login.wait()
            accepted = True
            if (
                not account
                or account.bot
                or account.id != self.settings.operator_account_id
            ):
                self.state = "wrong_account"
                return
            async with asyncio.timeout(15):
                channel = await channel_access(
                    client, self.settings.operator_channel_id, remove=True
                )
            with FileLock(str(self.directory / "operator.lock"), timeout=0):
                if not self.session_available():
                    save_owner_session(self.directory, client.session, channel)
                else:
                    await client.log_out()
                    accepted = False
            self.state = "ready"
        except SessionPasswordNeededError:
            self.state = "two_factor"
        except TimeoutError:
            self.state = "expired"
        except (
            OperatorError,
            RPCError,
            Timeout,
            TypeError,
            ValueError,
            OSError,
            SQLiteError,
        ):
            self.state = "failed"
        finally:
            if accepted and self.state != "ready":
                with suppress(RPCError, OSError):
                    await client.log_out()
            await client.disconnect()

    async def start(self) -> dict:
        if self.session_available():
            self.state = "ready"
        if self.state == "ready" or (self.attempt and not self.attempt.done()):
            return {"state": self.state}
        client = self.client(MemorySession())
        try:
            async with asyncio.timeout(8):
                await client.connect()
                login = await client.qr_login()
                image = encode_qr(login.url)
        except BaseException:
            await client.disconnect()
            raise
        self.state = "waiting"
        self.attempt = asyncio.create_task(self.finish(client, login))
        return {"state": "waiting", "image": image}

    async def audit(self, start: datetime, end: datetime) -> dict:
        now = datetime.now(UTC)
        if not now - timedelta(hours=48) <= start < end <= now:
            return {"state": "outside_window"}
        path = self.directory / OWNER_SESSION
        if not self.session_available():
            return {"state": "none"}
        with FileLock(str(self.directory / "operator.lock"), timeout=0):
            client = self.client(str(path))
            try:
                await client.connect()
                account = await client.get_me()
                if (
                    not account
                    or account.bot
                    or account.id != self.settings.operator_account_id
                ):
                    self.state = "failed"
                    (self.directory / OWNER_READY).unlink(missing_ok=True)
                    return {"state": "failed"}
                channel = await channel_access(
                    client, self.settings.operator_channel_id, remove=False
                )
                members = await collect_joins(client, channel, start, end)
            finally:
                await client.disconnect()
            with closing(open_journal(self.directory / "operator.sqlite3")) as database:
                audit = save_audit(
                    database,
                    account.id,
                    self.settings.operator_channel_id,
                    start,
                    end,
                    members,
                )
                report = self.directory / f"audit-{audit}.csv"
                export_candidates(database, audit, report)
            encoded = base64.b64encode(report.read_bytes()).decode("ascii")
            return {
                "state": "audit",
                "id": audit,
                "count": len(members),
                "file": encoded,
            }

    async def request(self, request: dict) -> dict:
        if (
            not isinstance(request, dict)
            or request.get("owner") != self.settings.operator_account_id
            or request.get("channel") != self.settings.operator_channel_id
        ):
            return {"state": "denied"}
        action = request.get("action")
        if action == "status":
            return {"state": "ready" if self.session_available() else self.state}
        if self.lock.locked():
            return {"state": "busy"}
        async with self.lock:
            if action == "start":
                return await self.start()
            if action == "audit":
                start = datetime.fromisoformat(request["start"])
                end = datetime.fromisoformat(request["end"])
                if start.tzinfo is None or end.tzinfo is None:
                    return {"state": "outside_window"}
                return await self.audit(start, end)
        return {"state": "denied"}


async def send_request(action: str, channel: int, owner: int, **data) -> dict:
    try:
        async with asyncio.timeout(55 if action == "audit" else 12):
            reader, writer = await asyncio.open_unix_connection(
                SOCKET, limit=MAX_RESPONSE
            )
            try:
                request = {"action": action, "channel": channel, "owner": owner, **data}
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
                return json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, ValueError):
        return {"state": "unavailable"}


async def serve(operator: OwnerOperator) -> None:
    async def handle(reader, writer):
        try:
            async with asyncio.timeout(50):
                result = await operator.request(json.loads(await reader.readline()))
            message = json.dumps(result).encode() + b"\n"
            if len(message) > MAX_RESPONSE:
                message = b'{"state":"report_saved"}\n'
        except (
            OperatorError,
            RPCError,
            Timeout,
            OSError,
            TypeError,
            KeyError,
            ValueError,
            SQLiteError,
        ):
            message = b'{"state":"failed"}\n'
        try:
            writer.write(message)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_unix_server(
        handle, path=SOCKET, limit=2048
    ) as server:
        SOCKET.chmod(0o660)
        await server.serve_forever()


def main() -> None:
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    directory = Path(DATA_DIR) / "operator"
    settings = Settings(_env_file=directory / "operator.env")
    if not all(
        (
            settings.api_id,
            settings.api_hash,
            settings.operator_account_id,
            settings.operator_channel_id,
        )
    ):
        raise SystemExit("Не настроены API_ID, API_HASH или владелец канала.")
    asyncio.run(serve(OwnerOperator(directory, settings)))


if __name__ == "__main__":
    main()
