from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, event, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine


def _configure_connection(connection, _record) -> None:
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=FULL")
    finally:
        cursor.close()


def _upgrade(connection) -> None:
    config = Config()
    config.set_main_option(
        "script_location",
        str(Path(__file__).with_name("migrations")).replace("%", "%%"),
    )
    config.attributes["connection"] = connection
    command.upgrade(config, "head")


class Database:
    def __init__(self, path: Path) -> None:
        self.engine = create_async_engine(
            URL.create("sqlite+aiosqlite", database=str(path))
        )
        event.listen(self.engine.sync_engine, "connect", _configure_connection)

    async def initialize(self) -> None:
        async with self.engine.connect() as connection:
            mode = (
                await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            ).scalar_one()
            if mode != "wal":
                raise ValueError("SQLite не смогла включить WAL в DATA_DIR.")
            await connection.commit()
        async with self.transaction() as connection:
            await connection.run_sync(_upgrade)

    @asynccontextmanager
    async def transaction(self):
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            yield connection

    async def rows(self, sql: str, **params) -> list[dict]:
        async with self.engine.connect() as connection:
            return await rows(connection, sql, **params)

    async def one(self, sql: str, **params) -> dict | None:
        result = await self.rows(sql, **params)
        return result[0] if result else None

    async def write(self, sql: str, **params) -> int:
        async with self.transaction() as connection:
            return (await execute(connection, sql, **params)).rowcount

    async def close(self) -> None:
        await self.engine.dispose()


async def execute(connection: AsyncConnection, sql: str, **params):
    return await connection.execute(text(sql), params)


async def rows(connection: AsyncConnection, sql: str, **params) -> list[dict]:
    return [dict(row) for row in (await execute(connection, sql, **params)).mappings()]
