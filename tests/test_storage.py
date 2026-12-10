import asyncio
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from time import time

from alembic import command as migrations
from alembic.config import Config
from filelock import FileLock

from app.config import Settings
from app.database import Database
from app.live import LiveProtection, MemberEvent
from app.mtproto import MTProto
from app.scans import start_scan


def app_command(data_dir, *args):
    script = """
import sys
from app import config
from app.__main__ import main

config.DATA_DIR = sys.argv.pop(1)
main()
"""
    return sys.executable, "-c", script, str(data_dir), *args


def test_data_dir_is_fixed_despite_environment_and_dotenv(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    dotenv.write_text("DATA_DIR=/override-from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("DATA_DIR", "/override-from-environment")
    for settings in (
        Settings(_env_file=dotenv),
        Settings(_env_file=None, data_dir=tmp_path),
    ):
        assert settings.database_path.as_posix() == "/app/data/antiraid.sqlite3"
        assert settings.reports_dir.as_posix() == "/app/data/reports"
        assert settings.sessions_dir.as_posix() == "/app/data/sessions"
    monkeypatch.delenv("DATA_DIR")
    assert Settings(_env_file=dotenv).data_dir.as_posix() == "/app/data"


async def test_data_survives_new_engine_and_cli(db, settings):
    job = await start_scan(db, -1001, 1)
    await db.write("UPDATE scan_progress SET page_offset=200 WHERE job_id=:id", id=job)
    await LiveProtection(db, (60,)).record(
        MemberEvent(-1001, 2**42, 17, int(time()), "join", "member", False)
    )
    await db.close()
    env = {**os.environ, "PYTHONUTF8": "1"}
    command = app_command(settings.data_dir, "--check-storage")
    second = await asyncio.to_thread(
        subprocess.run,
        command,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=True,
    )
    assert str(settings.database_path) in second.stdout
    assert settings.reports_dir.is_dir() and settings.sessions_dir.is_dir()
    with sqlite3.connect(settings.database_path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert connection.execute(
            "SELECT page_offset FROM scan_progress"
        ).fetchone() == (200,)
        assert connection.execute("SELECT user_id FROM member_events").fetchone() == (
            2**42,
        )
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)


async def test_init_is_idempotent_and_delete_is_scoped(db, settings):
    second = Database(settings.database_path)
    try:
        await second.initialize()
        await start_scan(db, -1001, 1)
        other = await start_scan(db, -1002, 2)
        await second.write("DELETE FROM chats WHERE id=-1001")
        assert await db.rows("SELECT id,chat_id FROM scan_jobs") == [
            {"id": other, "chat_id": -1002}
        ]
        assert await db.rows("PRAGMA foreign_key_check") == []
    finally:
        await second.close()


async def test_telegram_session_uses_persistent_directory(settings):
    from pydantic import SecretStr

    settings.api_id = 100
    settings.api_hash = SecretStr("fixture")
    settings.prepare_data_dir()
    mtproto = MTProto(settings, "999:fixture", 999)
    try:
        assert (settings.sessions_dir / "bot-999.session").is_file()
    finally:
        await mtproto.close()


def test_committed_write_survives_abrupt_process_exit(settings):
    script = """
import asyncio, os, sys
from app import config
from app.database import Database

async def write():
    config.DATA_DIR = sys.argv[1]
    settings = config.Settings(_env_file=None)
    settings.prepare_data_dir()
    db = Database(settings.database_path)
    await db.initialize()
    await db.write('INSERT INTO users VALUES (123, 1)')
    os._exit(0)

asyncio.run(write())
"""
    subprocess.run(
        [sys.executable, "-c", script, str(settings.data_dir)],
        check=True,
        capture_output=True,
    )
    assert settings.database_path.with_name("antiraid.sqlite3-wal").is_file()
    with sqlite3.connect(settings.database_path) as connection:
        assert connection.execute("SELECT id FROM users").fetchall() == [(123,)]


async def test_second_process_cannot_start_but_can_check_storage(db, settings):
    env = {
        **os.environ,
        "BOT_TOKEN": "999:fixture",
        "PYTHONUTF8": "1",
    }
    command = app_command(settings.data_dir)
    with FileLock(settings.database_path.with_suffix(".lock"), timeout=0, mode=0o600):
        duplicate = await asyncio.to_thread(
            subprocess.run, command, env=env, capture_output=True, encoding="utf-8"
        )
        diagnostic = await asyncio.to_thread(
            subprocess.run,
            (*command, "--check-storage"),
            env=env,
            capture_output=True,
            encoding="utf-8",
            check=True,
        )
    assert duplicate.returncode != 0 and "уже запущен" in duplicate.stderr
    assert "active process" in diagnostic.stdout
    assert await db.one("SELECT id FROM users WHERE id=1") == {"id": 1}


async def test_upgrade_preserves_existing_review_and_deepscan_progress(settings):
    settings.prepare_data_dir()
    db = Database(settings.database_path)
    location = Path(__file__).resolve().parents[1] / "app/database/migrations"

    def migrate(connection, version):
        config = Config()
        config.set_main_option("script_location", str(location).replace("%", "%%"))
        config.attributes["connection"] = connection
        migrations.upgrade(config, version)

    try:
        async with db.transaction() as connection:
            await connection.run_sync(migrate, "0004")
        await db.write(
            "INSERT INTO chats(id,kind,title,connected_at) VALUES(-1001,'supergroup','Existing',1)"
        )
        await db.write("""
            INSERT INTO risk_assessments(chat_id,user_id,update_id,created_at,account_risk,confidence,evidence,algorithm,action)
            VALUES(-1001,123,2,1,50,'low','[]','rules-2','review')
        """)
        job = await start_scan(db, -1001, 1)
        await db.write(
            "UPDATE scan_progress SET page_offset=200 WHERE job_id=:id", id=job
        )
        async with db.transaction() as connection:
            await connection.run_sync(migrate, "0007")
        await db.write("""
            INSERT INTO scan_members VALUES
            (1,10,300,0,0,1,'review','["Метки Telegram: SCAM"]'),
            (1,11,300,0,0,1,'review','["Метки Telegram: FAKE"]'),
            (1,12,300,0,0,1,'review','["Сходство аватарок"]')
        """)
        await db.write("INSERT INTO detection_clusters VALUES(1,1,300,12,3)")
        await db.write("""
            INSERT INTO moderation_confirmations(token,chat_id,target_id,actor_id,action,expires_at,scan_job_id)
            VALUES('old-scan',-1001,11,1,'remove',9999999999,1),
                  ('unban',-1001,12,1,'unban',9999999999,NULL)
        """)
        await db.initialize()
        assert await db.one("SELECT version_num FROM alembic_version") == {
            "version_num": "0008"
        }
        assert await db.one("SELECT page_offset,revision FROM scan_progress") == {
            "page_offset": 200,
            "revision": 0,
        }
        assert await db.one("SELECT user_id,action FROM risk_assessments") == {
            "user_id": 123,
            "action": "review",
        }
        assert await db.rows("SELECT user_id FROM scan_members WHERE assessment='review'") == [
            {"user_id": 12}
        ]
        assert await db.rows("SELECT token FROM moderation_confirmations") == [{"token": "unban"}]
        assert await db.rows("SELECT id FROM detection_clusters") == []
        assert await db.rows("PRAGMA foreign_key_check") == []
    finally:
        await db.close()
