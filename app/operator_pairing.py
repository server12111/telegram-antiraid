import asyncio
import base64
import json
import logging
import os
import sqlite3
from contextlib import closing, suppress
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from sqlite3 import Error as SQLiteError
from tempfile import TemporaryDirectory

import qrcode
from filelock import FileLock, Timeout
from telethon import TelegramClient
from telethon.errors import (
    AuthKeyError,
    FloodWaitError,
    RPCError,
    SessionPasswordNeededError,
    UnauthorizedError,
)
from telethon.sessions import MemorySession, SQLiteSession

from app.config import DATA_DIR, Settings
from app.raid_operator import (
    OWNER_READY,
    OWNER_SELECTED,
    OWNER_SESSION,
    OperatorError,
    channel_access,
    collect_audit,
    export_candidates,
    open_journal,
    save_audit,
    session_account,
    snapshot_coverage,
)

SOCKET = Path("/run/antiraid-operator/owner.sock")
MAX_RESPONSE = 1_048_576


def encode_qr(url: str) -> str:
    output = BytesIO()
    qrcode.make(url).save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("ascii")


def save_owner_session(directory: Path, memory, channel, account: int) -> None:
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
        marker = Path(stage) / OWNER_READY
        marker.write_text(str(account), encoding="ascii")
        marker.replace(directory / OWNER_READY)


class OwnerOperator:
    def __init__(self, directory: Path, settings: Settings):
        self.directory = directory
        self.settings = settings
        self.lock = asyncio.Lock()
        self.attempt: asyncio.Task | None = None
        self.audit_task: asyncio.Task | None = None
        self.audit_account: int | None = None
        self.state = "ready" if self.session_available() else "none"

    def session_available(self) -> bool:
        return self.connected_account() is not None

    def connected_account(self) -> int | None:
        return session_account(self.directory, self.settings.operator_account_id)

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

    async def finish(self, client, login, expected: int) -> None:
        accepted = False
        self.state = "waiting"
        try:
            account = await login.wait()
            accepted = True
            if not account or account.bot or account.id != expected:
                self.state = "wrong_account"
                return
            async with asyncio.timeout(15):
                channel = await channel_access(
                    client, self.settings.operator_channel_id, remove=True
                )
            with FileLock(str(self.directory / "operator.lock"), timeout=0):
                if not self.session_available():
                    save_owner_session(
                        self.directory, client.session, channel, expected
                    )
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

    async def start(self, expected: int) -> dict:
        connected = self.connected_account()
        if connected is not None:
            self.state = "ready"
            if connected == expected:
                return {"state": "ready"}
            with FileLock(str(self.directory / "operator.lock"), timeout=0):
                paired = self.client(str(self.directory / OWNER_SESSION))
                try:
                    async with asyncio.timeout(6):
                        await paired.connect()
                        user = await paired.get_me()
                except (AuthKeyError, UnauthorizedError):
                    user = None
                finally:
                    await paired.disconnect()
                if user and user.id == connected:
                    return {"state": "connected_other"}
                self.invalidate_session()
        elif self.state == "ready":
            self.state = "none"
        if self.state == "ready" or (self.attempt and not self.attempt.done()):
            return {"state": self.state}
        with FileLock(str(self.directory / "operator.lock"), timeout=0):
            (self.directory / OWNER_SELECTED).write_text(
                str(expected), encoding="ascii"
            )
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
        self.attempt = asyncio.create_task(self.finish(client, login, expected))
        return {"state": "waiting", "image": image}

    async def audit(
        self,
        start: datetime,
        end: datetime,
        participants: bool = False,
        *,
        paired_account: int | None = None,
    ) -> dict:
        now = datetime.now(UTC)
        if not start < end <= now:
            return {"state": "outside_window"}
        path = self.directory / OWNER_SESSION
        with FileLock(str(self.directory / "operator.lock"), timeout=0):
            expected = self.connected_account()
            if expected is None:
                return {"state": "none"}
            if paired_account is not None and expected != paired_account:
                return {"state": "account_changed"}
            client = self.client(str(path))
            try:
                await client.connect()
                account = await client.get_me()
                if not account or account.bot or account.id != expected:
                    return self.invalidate_session()
                channel = await channel_access(
                    client, self.settings.operator_channel_id, remove=False
                )
                members, snapshot = await collect_audit(
                    client, channel, start, end, participants=participants
                )
            except (AuthKeyError, UnauthorizedError):
                return self.invalidate_session()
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
                    snapshot,
                )
                report = self.directory / f"audit-{audit}.csv"
                export_candidates(database, audit, report, snapshot)
            encoded = base64.b64encode(report.read_bytes()).decode("ascii")
            return {
                "state": "audit",
                "id": audit,
                "count": len(members),
                "coverage": snapshot.coverage() if snapshot is not None else None,
                "file": encoded,
            }

    def invalidate_session(self) -> dict:
        self.state = "reauthorize"
        (self.directory / OWNER_READY).unlink(missing_ok=True)
        return {"state": self.state}

    async def run_audit(
        self, start: datetime, end: datetime, participants: bool, account: int
    ) -> dict:
        try:
            async with asyncio.timeout(180):
                return await self.audit(
                    start, end, participants, paired_account=account
                )
        except FloodWaitError as issue:
            return {"state": "flood", "seconds": issue.seconds}
        except Timeout:
            return {"state": "busy"}
        except (OperatorError, RPCError, OSError, SQLiteError, ValueError):
            return {"state": "failed"}

    def audit_status(self) -> dict:
        connected = self.connected_account()
        using_current_result = self.audit_account == connected or (
            connected is None and self.state == "reauthorize"
        )
        if self.audit_task is None or not using_current_result:
            journal = self.directory / "operator.sqlite3"
            if journal.is_file():
                with closing(
                    sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)
                ) as database:
                    audits = database.execute(
                        """
                        SELECT a.id,(SELECT count(*) FROM candidates c WHERE c.audit_id=a.id)
                        FROM audits a WHERE a.account_id=? AND a.channel_id=? ORDER BY a.id DESC
                        """,
                        (
                            connected or self.settings.operator_account_id,
                            self.settings.operator_channel_id,
                        ),
                    )
                    for audit, count in audits:
                        report = self.directory / f"audit-{audit}.csv"
                        if report.is_file():
                            return {
                                "state": "audit",
                                "id": audit,
                                "count": count,
                                "coverage": snapshot_coverage(database, audit),
                                "file": base64.b64encode(report.read_bytes()).decode(
                                    "ascii"
                                ),
                            }
            return {"state": "no_audit"}
        if not self.audit_task.done():
            return {"state": "audit_running"}
        return self.audit_task.result()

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
        if action == "audit_status":
            return self.audit_status()
        if self.lock.locked():
            return {"state": "busy"}
        async with self.lock:
            if action == "start":
                target = request.get("target", self.settings.operator_account_id)
                if type(target) is not int or not 0 < target < 2**52:
                    return {"state": "denied"}
                return await self.start(target)
            if action == "audit":
                start = datetime.fromisoformat(request["start"])
                end = datetime.fromisoformat(request["end"])
                if start.tzinfo is None or end.tzinfo is None:
                    return {"state": "outside_window"}
                now = datetime.now(UTC)
                if not start < end <= now:
                    return {"state": "outside_window"}
                account = self.connected_account()
                if account is None:
                    return {"state": self.state}
                if self.audit_task and not self.audit_task.done():
                    return {
                        "state": "audit_running"
                        if self.audit_account == account
                        else "busy"
                    }
                participants = request.get("participants") is True
                self.audit_account = account
                self.audit_task = asyncio.create_task(
                    self.run_audit(start, end, participants, account)
                )
                return {"state": "audit_running"}
        return {"state": "denied"}


async def send_request(action: str, channel: int, owner: int, **data) -> dict:
    try:
        async with asyncio.timeout(12):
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
            async with asyncio.timeout(10):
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
