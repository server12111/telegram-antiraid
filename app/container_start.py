import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from stat import S_IMODE, S_ISREG

from app.config import DATA_DIR

APP_UID = 10001
APP_GID = 10001
DATABASE_FILES = re.compile(r"antiraid\.(?:lock|sqlite3(?:-(?:wal|shm|journal))?)")
REPORT_FILES = re.compile(r"scan-[0-9]+\.csv")
SESSION_FILES = re.compile(r"bot-[0-9]+\.session(?:-(?:wal|shm|journal))?")


def _set_access(fd: int, mode: int, info: os.stat_result) -> None:
    if (info.st_uid, info.st_gid) != (APP_UID, APP_GID):
        os.fchown(fd, APP_UID, APP_GID)
    if S_IMODE(info.st_mode) != mode:
        os.fchmod(fd, mode)


@contextmanager
def _prepare_directory(path: Path | str, parent: int | None = None):
    try:
        os.mkdir(path, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        _set_access(fd, 0o700, os.fstat(fd))
        yield fd
    finally:
        os.close(fd)


def _prepare_existing_files(parent: int, pattern: re.Pattern[str]) -> None:
    for name in os.listdir(parent):
        if not pattern.fullmatch(name):
            continue
        try:
            entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                continue
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
        except FileNotFoundError:
            continue
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino, info.st_nlink) == (
                entry.st_dev,
                entry.st_ino,
                1,
            ):
                _set_access(fd, 0o600, info)
        finally:
            os.close(fd)


def prepare_storage(path: Path) -> None:
    with _prepare_directory(path) as data:
        _prepare_existing_files(data, DATABASE_FILES)
        with _prepare_directory("reports", data) as reports:
            _prepare_existing_files(reports, REPORT_FILES)
        with _prepare_directory("sessions", data) as sessions:
            _prepare_existing_files(sessions, SESSION_FILES)


def main() -> None:
    command = sys.argv[1:]
    if not command:
        raise SystemExit("No container command was supplied.")
    if os.geteuid() == 0:
        try:
            prepare_storage(Path(DATA_DIR))
        except OSError as issue:
            print(
                f"Не удалось настроить права тома {DATA_DIR}: {issue.strerror or type(issue).__name__}.",
                file=sys.stderr,
            )
        try:
            os.setgroups([])
            os.setgid(APP_GID)
            os.setuid(APP_UID)
        except OSError:
            raise SystemExit(
                f"Контейнеру не удалось перейти на UID:GID {APP_UID}:{APP_GID}."
            ) from None
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()
