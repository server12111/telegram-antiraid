import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app import config, container_start


@pytest.mark.parametrize(
    "root,prep_error", [(True, False), (True, True), (False, False)]
)
def test_container_prepares_volume_and_drops_privileges_before_exec(
    monkeypatch, capsys, root, prep_error
):
    operations = Mock()
    operations.geteuid.return_value = 0 if root else 10001
    prepare = Mock(
        side_effect=PermissionError(13, "Permission denied") if prep_error else None
    )
    monkeypatch.setattr(container_start, "os", operations)
    monkeypatch.setattr(container_start, "prepare_storage", prepare)
    command = ["/usr/local/bin/python", "-I", "-m", "app"]
    monkeypatch.setattr(container_start.sys, "argv", ["container_start", *command])
    container_start.main()
    expected = [call.geteuid()]
    if root:
        prepare.assert_called_once_with(Path("/app/data"))
        expected += [call.setgroups([]), call.setgid(10001), call.setuid(10001)]
    else:
        prepare.assert_not_called()
    assert operations.mock_calls == [*expected, call.execvp(command[0], command)]
    assert ("Permission denied" in capsys.readouterr().err) is prep_error


def test_container_repairs_only_expected_regular_data_files(monkeypatch):
    mount = Path("/app/data")
    files = {
        10: {
            "antiraid.sqlite3": (11, stat.S_IFREG, 1),
            "antiraid.sqlite3-wal": (12, stat.S_IFLNK, 1),
            "antiraid.sqlite3-shm": (13, stat.S_IFREG, 2),
            "unrelated.txt": (14, stat.S_IFREG, 1),
        },
        20: {"scan-1.csv": (21, stat.S_IFREG, 1)},
        30: {"bot-1.session": (31, stat.S_IFREG, 1)},
    }
    directory_fds = {(None, mount): 10, (10, "reports"): 20, (10, "sessions"): 30}
    metadata = {
        fd: SimpleNamespace(
            st_ino=fd,
            st_dev=1,
            st_uid=0,
            st_gid=0,
            st_mode=kind | 0o644,
            st_nlink=nlinks,
        )
        for entries in files.values()
        for fd, kind, nlinks in entries.values()
    }
    metadata.update(
        {
            fd: SimpleNamespace(st_uid=0, st_gid=0, st_mode=stat.S_IFDIR | 0o755)
            for fd in directory_fds.values()
        }
    )

    def open_path(path, flags, *, dir_fd):
        assert flags & 4
        return directory_fds[(dir_fd, path)] if flags & 2 else files[dir_fd][path][0]

    def stat_path(name, *, dir_fd, follow_symlinks):
        assert not follow_symlinks
        return metadata[files[dir_fd][name][0]]

    fake_os = SimpleNamespace(
        O_RDONLY=1,
        O_DIRECTORY=2,
        O_NOFOLLOW=4,
        O_NONBLOCK=8,
        mkdir=Mock(),
        open=Mock(side_effect=open_path),
        close=Mock(),
        listdir=lambda fd: list(files[fd]),
        stat=stat_path,
        fstat=metadata.__getitem__,
        fchown=Mock(),
        fchmod=Mock(),
    )
    monkeypatch.setattr(container_start, "os", fake_os)
    container_start.prepare_storage(mount)
    assert fake_os.fchown.call_args_list == [
        call(fd, 10001, 10001) for fd in (10, 11, 20, 21, 30, 31)
    ]
    assert fake_os.fchmod.call_args_list == [
        call(fd, mode)
        for fd, mode in (
            (10, 0o700),
            (11, 0o600),
            (20, 0o700),
            (21, 0o600),
            (30, 0o700),
            (31, 0o600),
        )
    ]


@pytest.mark.skipif(
    os.name != "posix", reason="Requires POSIX descriptor-based permissions"
)
def test_volume_preparation_uses_real_permissions_and_keeps_contents(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(container_start, "APP_UID", os.getuid())
    monkeypatch.setattr(container_start, "APP_GID", os.getgid())
    database = tmp_path / "antiraid.sqlite3"
    database.write_bytes(b"data")
    database.chmod(0o644)
    other = tmp_path / "unrelated.bin"
    other.write_bytes(b"other")
    other.chmod(0o644)
    (tmp_path / "antiraid.sqlite3-wal").symlink_to(other)
    container_start.prepare_storage(tmp_path)
    assert (
        database.read_bytes() == b"data"
        and stat.S_IMODE(database.stat().st_mode) == 0o600
    )
    assert (
        other.read_bytes() == b"other" and stat.S_IMODE(other.stat().st_mode) == 0o644
    )
    assert stat.S_IMODE((tmp_path / "reports").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "sessions").stat().st_mode) == 0o700


def test_unwritable_mount_reports_the_server_configuration_fix(settings, monkeypatch):
    monkeypatch.setattr(config.os, "geteuid", lambda: 1234, raising=False)
    monkeypatch.setattr(config.os, "getegid", lambda: 5678, raising=False)
    original_access = os.access
    monkeypatch.setattr(
        config.os,
        "access",
        lambda path, mode: path != settings.reports_dir and original_access(path, mode),
    )
    with pytest.raises(ValueError, match=r"UID:GID 1234:5678") as error:
        settings.prepare_data_dir()
    assert str(settings.reports_dir) in str(error.value)
