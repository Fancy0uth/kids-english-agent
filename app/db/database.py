from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.config import settings
from app.db.models import Base


def make_engine(url: str) -> AsyncEngine:
    engine = create_async_engine(url)

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


engine = make_engine(settings.database_url)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def init_db(bind: AsyncEngine = engine) -> None:
    async with bind.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # create_all does not add columns to existing SQLite databases.
        columns = {row[1] for row in await conn.exec_driver_sql("PRAGMA table_info(child_memory)")}
        if "follow_up_status" not in columns:
            await conn.exec_driver_sql(
                "ALTER TABLE child_memory ADD COLUMN follow_up_status TEXT NOT NULL DEFAULT 'none' "
                "CHECK (follow_up_status IN ('none','open','followed_up'))"
            )
        if "follow_up_hint" not in columns:
            await conn.exec_driver_sql("ALTER TABLE child_memory ADD COLUMN follow_up_hint TEXT DEFAULT ''")
