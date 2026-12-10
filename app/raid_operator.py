import argparse
import asyncio
import csv
import logging
import os
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock, Timeout
from telethon import TelegramClient, functions, types, utils
from telethon.errors import (
    BadRequestError,
    ChatAdminRequiredError,
    FloodWaitError,
    ForbiddenError,
    RPCError,
    UserNotParticipantError,
)

from app.config import DATA_DIR, Settings
from app.removal_guard import guard_status

AUDIT_FIELDS = ("user_id", "joined_at", "source", "evidence")
OWNER_SESSION = "owner.session"
OWNER_READY = "owner.ready"
OWNER_SELECTED = "owner.selected"
JOIN_TYPES = {
    types.ChannelAdminLogEventActionParticipantJoin: "direct",
    types.ChannelAdminLogEventActionParticipantJoinByInvite: "invite_link",
    types.ChannelAdminLogEventActionParticipantJoinByRequest: "join_request",
}


class OperatorError(Exception):
    pass


@dataclass(frozen=True)
class SubscriberSnapshot:
    subscribers: dict[int, int | None]
    total: int | None

    def coverage(self) -> dict:
        return {
            "visible": len(self.subscribers),
            "dated": sum(joined is not None for joined in self.subscribers.values()),
            "total": self.total,
        }


def read_account(path: Path, default: int | None = None) -> int | None:
    try:
        value = path.read_text(encoding="ascii").strip()
        account = int(value) if value else default
    except (OSError, ValueError):
        return None
    return account if account is not None and 0 < account < 2**52 else None


def session_account(directory: Path, owner: int | None) -> int | None:
    if not (directory / OWNER_SESSION).is_file():
        return None
    return read_account(directory / OWNER_READY, owner)


def parse_timestamp(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is None:
            raise ValueError
        return result.astimezone(UTC)
    except ValueError as issue:
        raise argparse.ArgumentTypeError(
            "Укажите дату и часовой пояс в формате ISO 8601."
        ) from issue


def open_journal(path: Path) -> sqlite3.Connection:
    database = sqlite3.connect(path)
    database.row_factory = sqlite3.Row
    database.execute("PRAGMA foreign_keys=ON")
    database.executescript("""
        CREATE TABLE IF NOT EXISTS audits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
            start_at INTEGER NOT NULL, end_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS candidates (
            audit_id INTEGER NOT NULL REFERENCES audits(id), user_id INTEGER NOT NULL,
            joined_at INTEGER NOT NULL, source TEXT NOT NULL,
            PRIMARY KEY (audit_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS subscriber_snapshots (
            audit_id INTEGER PRIMARY KEY REFERENCES audits(id) ON DELETE CASCADE,
            visible INTEGER NOT NULL, dated INTEGER NOT NULL, total INTEGER
        );
        CREATE TABLE IF NOT EXISTS actions (
            channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL, joined_at INTEGER NOT NULL,
            audit_id INTEGER NOT NULL REFERENCES audits(id), evidence TEXT NOT NULL,
            status TEXT NOT NULL,
            PRIMARY KEY (channel_id,user_id,joined_at)
        );
    """)
    return database


async def channel_access(client, channel: str | int, *, remove: bool) -> types.Channel:
    try:
        entity = await client.get_entity(channel)
    except ValueError:
        if not isinstance(channel, int):
            raise
        entity = next(
            (
                dialog.entity
                for dialog in await client.get_dialogs()
                if dialog.id == channel
            ),
            None,
        )
    if not isinstance(entity, types.Channel) or not entity.broadcast:
        raise OperatorError(
            "Выберите канал Telegram, в котором аккаунт является администратором."
        )
    if isinstance(channel, int) and utils.get_peer_id(entity) != channel:
        raise OperatorError("Telegram вернул другой канал.")
    if not (
        entity.creator
        or entity.admin_rights
        and (not remove or entity.admin_rights.ban_users)
    ):
        raise OperatorError(
            "Проверьте права администратора и право блокировать подписчиков."
        )
    return entity


async def collect_joins(client, channel, start: datetime, end: datetime) -> dict:
    members = {}
    async for event in client.iter_admin_log(channel, join=True, invite=True):
        if event.date < start:
            break
        if event.date >= end:
            continue
        if isinstance(event.action, types.ChannelAdminLogEventActionParticipantInvite):
            user = getattr(event.action.participant, "user_id", None)
            source = "added_by_admin"
        else:
            user = event.user_id
            source = JOIN_TYPES.get(type(event.action))
        if source and user and user > 0:
            members.setdefault(user, (int(event.date.timestamp()), source))
    return members


async def collect_subscribers(client, channel) -> SubscriberSnapshot:
    try:
        full = await client(functions.channels.GetFullChannelRequest(channel))
        total = full.full_chat.participants_count
    except (ChatAdminRequiredError, ForbiddenError):
        total = None
    subscribers = {}
    offset = 0
    while True:
        page = await client(
            functions.channels.GetParticipantsRequest(
                channel,
                types.ChannelParticipantsRecent(),
                offset,
                200,
                0,
            )
        )
        if not isinstance(page, types.channels.ChannelParticipants):
            raise OperatorError("Telegram не вернул страницу подписчиков.")
        if not page.participants:
            break
        previous = len(subscribers)
        for member in page.participants:
            user = getattr(member, "user_id", None)
            if (
                isinstance(member, types.ChannelParticipantBanned)
                and not member.left
                and isinstance(member.peer, types.PeerUser)
            ):
                user = member.peer.user_id
            if not user or user <= 0:
                continue
            date = member.date if isinstance(member, types.ChannelParticipant) else None
            if subscribers.get(user) is None:
                subscribers[user] = int(date.timestamp()) if date is not None else None
        if len(subscribers) == previous:
            break
        offset += len(page.participants)
    return SubscriberSnapshot(subscribers, total)


async def collect_audit(
    client, channel, start: datetime, end: datetime, *, participants: bool = False
) -> tuple[dict, SubscriberSnapshot | None]:
    if not participants and start >= datetime.now(UTC) - timedelta(hours=48):
        try:
            members = await collect_joins(client, channel, start, end)
        except (ChatAdminRequiredError, ForbiddenError):
            members = {}
        if members:
            return members, None
    snapshot = await collect_subscribers(client, channel)
    begin, finish = start.timestamp(), end.timestamp()
    candidates = {
        user: (joined, "participant_snapshot")
        for user, joined in snapshot.subscribers.items()
        if joined is not None and begin <= joined < finish
    }
    return candidates, snapshot


def save_audit(database, account, channel, start, end, members, snapshot=None) -> int:
    with database:
        audit = database.execute(
            "INSERT INTO audits(account_id,channel_id,start_at,end_at) VALUES(?,?,?,?)",
            (account, channel, int(start.timestamp()), int(end.timestamp())),
        ).lastrowid
        database.executemany(
            "INSERT INTO candidates VALUES(?,?,?,?)",
            (
                (audit, user, joined, source)
                for user, (joined, source) in members.items()
            ),
        )
        if snapshot is not None:
            coverage = snapshot.coverage()
            database.execute(
                "INSERT INTO subscriber_snapshots VALUES(?,?,?,?)",
                (audit, coverage["visible"], coverage["dated"], coverage["total"]),
            )
    return audit


def snapshot_coverage(database, audit: int) -> dict | None:
    if not database.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='subscriber_snapshots'"
    ).fetchone():
        return None
    row = database.execute(
        "SELECT visible,dated,total FROM subscriber_snapshots WHERE audit_id=?",
        (audit,),
    ).fetchone()
    return dict(zip(("visible", "dated", "total"), row)) if row is not None else None


def export_candidates(database, audit: int, path: Path, snapshot=None) -> None:
    with TemporaryDirectory(dir=path.parent) as stage:
        staged = Path(stage) / path.name
        with staged.open("x", encoding="utf-8", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(AUDIT_FIELDS)
            candidates = database.execute(
                "SELECT user_id,joined_at,source FROM candidates WHERE audit_id=? ORDER BY joined_at,user_id",
                (audit,),
            ).fetchall()
            for row in candidates:
                joined = datetime.fromtimestamp(row["joined_at"], UTC).isoformat()
                writer.writerow((row["user_id"], joined, row["source"], ""))
            if snapshot is not None:
                in_window = {row["user_id"] for row in candidates}
                for user, timestamp in snapshot.subscribers.items():
                    if user not in in_window:
                        joined = (
                            datetime.fromtimestamp(timestamp, UTC).isoformat()
                            if timestamp is not None
                            else ""
                        )
                        writer.writerow(
                            (user, joined, "participant_snapshot_other", "")
                        )
        os.link(staged, path)


def read_approved(database, audit: int, path: Path) -> dict[int, str]:
    known = {
        user: (joined, source)
        for user, joined, source in database.execute(
            "SELECT user_id,joined_at,source FROM candidates WHERE audit_id=?", (audit,)
        )
    }
    selected = {}
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames != list(AUDIT_FIELDS):
            raise OperatorError("Сохраните заголовки CSV из отчёта.")
        for row in reader:
            evidence = (row.get("evidence") or "").strip()
            if not evidence:
                continue
            if None in row or any(row[field] is None for field in AUDIT_FIELDS):
                raise OperatorError(f"Неверный формат CSV в строке {reader.line_num}.")
            try:
                user = int(row["user_id"])
            except (TypeError, ValueError) as issue:
                raise OperatorError(
                    f"Некорректный ID в строке {reader.line_num}."
                ) from issue
            if user not in known or user in selected or len(evidence) > 500:
                raise OperatorError(
                    f"Проверьте ID, дубликат или основание в строке {reader.line_num}."
                )
            try:
                source_joined_at = parse_timestamp(row["joined_at"]).timestamp()
            except (argparse.ArgumentTypeError, OSError, OverflowError) as issue:
                raise OperatorError(
                    f"Неверная дата вступления в строке {reader.line_num}."
                ) from issue
            if (source_joined_at, row["source"]) != known[user]:
                raise OperatorError(
                    f"Дата вступления или источник не совпадают с аудитом в строке {reader.line_num}."
                )
            selected[user] = evidence
    if not selected:
        raise OperatorError("В списке нет участников с подтверждённым основанием.")
    return selected


async def remove_approved(
    client, database, channel, audit, selected, *, check_guard: bool = False
) -> int:
    removed = 0
    for user, evidence in selected.items():
        joined = database.execute(
            "SELECT joined_at FROM candidates WHERE audit_id=? AND user_id=?",
            (audit["id"], user),
        ).fetchone()[0]
        key = (audit["channel_id"], user, joined)
        previous = database.execute(
            "SELECT status FROM actions WHERE channel_id=? AND user_id=? AND joined_at=?",
            key,
        ).fetchone()
        if previous:
            print(f"{user} · уже в журнале ({previous[0]}).", flush=True)
            continue
        try:
            peer = await client.get_input_entity(types.PeerUser(user))
            result = await client(
                functions.channels.GetParticipantRequest(channel, peer)
            )
        except (ValueError, UserNotParticipantError):
            print(f"{user} · членство не подтверждено.", flush=True)
            continue
        participant = result.participant
        if (
            not isinstance(participant, types.ChannelParticipant)
            or participant.user_id != user
            or int(participant.date.timestamp()) != joined
        ):
            print(f"{user} · состояние участника изменилось.", flush=True)
            continue
        if check_guard:
            status = await guard_status(audit["channel_id"], user)
            if status == "protected":
                print(f"{user} · в белом списке.", flush=True)
                continue
            if status != "allowed":
                raise OperatorError(
                    "Белый список и режим канала не подтверждены. Исключение остановлено."
                )
        with database:
            database.execute(
                "INSERT INTO actions VALUES(?,?,?,?,?,'pending')",
                (*key, audit["id"], evidence),
            )
        try:
            async with asyncio.timeout(15):
                await client(
                    functions.channels.EditBannedRequest(
                        channel,
                        peer,
                        types.ChatBannedRights(
                            until_date=datetime.now(UTC) + timedelta(minutes=5),
                            view_messages=True,
                        ),
                    )
                )
        except FloodWaitError:
            with database:
                database.execute(
                    "DELETE FROM actions WHERE channel_id=? AND user_id=? AND joined_at=?",
                    key,
                )
            raise
        except (BadRequestError, ForbiddenError):
            with database:
                database.execute(
                    "UPDATE actions SET status='rejected' WHERE channel_id=? AND user_id=? AND joined_at=?",
                    key,
                )
            raise
        with database:
            database.execute(
                "UPDATE actions SET status='done' WHERE channel_id=? AND user_id=? AND joined_at=?",
                key,
            )
        removed += 1
        print(f"{user} · исключён.", flush=True)
    return removed


async def run(args, client, database, directory, settings) -> None:
    await client.connect()
    try:
        if args.command == "login" and not await client.is_user_authorized():
            await client.start(
                phone=lambda: input("Номер Telegram: "),
                code_callback=lambda: getpass("Код Telegram: "),
            )
        me = await client.get_me()
        if not me or me.bot:
            raise OperatorError(
                "Войдите под отдельным аккаунтом администратора командой login."
            )
        expected = (
            session_account(directory, settings.operator_account_id)
            or read_account(directory / OWNER_SELECTED)
            or settings.operator_account_id
        )
        if expected is not None and me.id != expected:
            if args.command == "login":
                await client.log_out()
            raise OperatorError(
                "Войдите под выбранным аккаунтом администратора канала."
            )
        if args.command == "login":
            if settings.operator_channel_id is not None:
                await channel_access(client, settings.operator_channel_id, remove=True)
                (directory / OWNER_READY).write_text(str(me.id), encoding="ascii")
            print(f"Аккаунт администратора подключён · {me.id}")
        elif args.command == "audit":
            now = datetime.now(UTC)
            if not args.start < args.end <= now:
                raise OperatorError(
                    "Выберите завершившийся интервал с началом до конца."
                )
            reference = (
                int(args.channel)
                if args.channel.lstrip("-").isdigit()
                else args.channel
            )
            channel = await channel_access(client, reference, remove=False)
            if (
                settings.operator_channel_id is not None
                and utils.get_peer_id(channel) != settings.operator_channel_id
            ):
                raise OperatorError("Этот оператор привязан к другому каналу.")
            members, snapshot = await collect_audit(
                client, channel, args.start, args.end, participants=args.participants
            )
            audit = save_audit(
                database,
                me.id,
                utils.get_peer_id(channel),
                args.start,
                args.end,
                members,
                snapshot,
            )
            path = directory / f"audit-{audit}.csv"
            export_candidates(database, audit, path, snapshot)
            if snapshot is not None:
                total = (
                    snapshot.total
                    if snapshot.total is not None
                    else "неизвестного количества"
                )
                print(
                    f"Текущий список Telegram · получено {len(snapshot.subscribers)} из {total}."
                )
            print(f"Аудит №{audit} · {len(members)} вступивших. CSV · {path}")
        else:
            audit = database.execute(
                "SELECT * FROM audits WHERE id=?", (args.audit,)
            ).fetchone()
            if not audit or audit["account_id"] != me.id:
                raise OperatorError(
                    "Нужен аудит, созданный этим аккаунтом администратора."
                )
            if (
                settings.operator_channel_id is not None
                and audit["channel_id"] != settings.operator_channel_id
            ):
                raise OperatorError("Этот аудит относится к другому каналу.")
            channel = await channel_access(client, audit["channel_id"], remove=True)
            selected = read_approved(
                database, args.audit, directory / f"approved-{args.audit}.csv"
            )
            title = "".join(
                character for character in channel.title if character.isprintable()
            )
            print(
                f"Канал · {title} ({audit['channel_id']}). Подтверждено участников · {len(selected)}."
            )
            if (
                input(
                    f"Для применения введите «{audit['channel_id']}/{len(selected)}»: "
                ).strip()
                != f"{audit['channel_id']}/{len(selected)}"
            ):
                raise OperatorError("Подтверждение не совпало. Исключения не начались.")
            print(
                f"Исключено участников · {await remove_approved(client, database, channel, audit, selected, check_guard=settings.operator_channel_id is not None)}"
            )
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Аудит вступлений и точечное исключение из канала"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="Войти в аккаунт администратора")
    audit = commands.add_parser("audit", help="Выгрузить вступления из журнала канала")
    audit.add_argument("--channel", required=True)
    audit.add_argument("--from", dest="start", required=True, type=parse_timestamp)
    audit.add_argument("--to", dest="end", required=True, type=parse_timestamp)
    audit.add_argument(
        "--participants",
        action="store_true",
        help="Проверить текущий список подписчиков",
    )
    apply = commands.add_parser("apply", help="Обработать подтверждённый CSV")
    apply.add_argument("audit", type=int)
    args = parser.parse_args()
    if args.command in {"login", "apply"} and not sys.stdin.isatty():
        parser.error("Для входа и подтверждения нужна интерактивная сессия SSH.")
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    directory = Path(DATA_DIR) / "operator"
    if not directory.is_absolute():
        parser.error("Оператор запускается на Linux.")
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        settings = Settings(_env_file=directory / "operator.env")
        if not settings.api_id or not settings.api_hash:
            raise OperatorError("В operator.env нужны API_ID и API_HASH.")
        with (
            FileLock(str(directory / "operator.lock"), timeout=0),
            closing(open_journal(directory / "operator.sqlite3")) as database,
        ):
            session = directory / (
                OWNER_SESSION
                if settings.operator_account_id is not None
                else "administrator.session"
            )
            client = TelegramClient(
                str(session),
                settings.api_id,
                settings.api_hash.get_secret_value(),
                receive_updates=False,
                flood_sleep_threshold=0,
                request_retries=0,
                auto_reconnect=False,
            )
            asyncio.run(run(args, client, database, directory, settings))
    except FloodWaitError as issue:
        raise SystemExit(
            f"Лимит Telegram. Возобновите не раньше чем через {issue.seconds} с."
        ) from None
    except OperatorError as issue:
        raise SystemExit(str(issue)) from None
    except (OSError, ValueError, Timeout, RPCError, sqlite3.Error) as issue:
        raise SystemExit(
            f"Операция остановлена ({type(issue).__name__}). Сверьте результат с журналом."
        ) from None


if __name__ == "__main__":
    main()
