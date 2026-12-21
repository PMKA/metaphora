"""Database engine, sessions, migrations and the plugin key-value store."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from metaphora.db.tables import KeyValue, utcnow

log = logging.getLogger(__name__)
_HERE = Path(__file__).parent


def migrate(db_path: Path) -> None:
    """Bring the schema up to date. Safe to run on every start."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = Config(str(_HERE / "alembic.ini"))
    cfg.set_main_option("script_location", str(_HERE / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "head")


class Database:
    def __init__(self, db_path: Path) -> None:
        self.path = db_path
        self.engine: AsyncEngine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")

        @event.listens_for(self.engine.sync_engine, "connect")
        def _pragmas(dbapi_conn, _record):  # type: ignore[no-untyped-def]
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self._sessions() as s:
            try:
                yield s
                await s.commit()
            except BaseException:
                await s.rollback()
                raise

    async def close(self) -> None:
        await self.engine.dispose()


class DbKeyValueStore:
    """Key-value store backed by the kv table; what plugins keep tokens in."""

    def __init__(self, db: Database, prefix: str = "") -> None:
        self._db = db
        self._prefix = prefix

    async def get(self, key: str) -> str | None:
        async with self._db.session() as s:
            row = await s.scalar(select(KeyValue).where(KeyValue.key == self._prefix + key))
            return row.value if row else None

    async def set(self, key: str, value: str | None) -> None:
        async with self._db.session() as s:
            row = await s.get(KeyValue, self._prefix + key)
            if value is None:
                if row:
                    await s.delete(row)
            elif row:
                row.value, row.updated_at = value, utcnow()
            else:
                s.add(KeyValue(key=self._prefix + key, value=value))
