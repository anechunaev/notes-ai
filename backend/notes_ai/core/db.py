from functools import lru_cache

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from notes_ai.core.config import get_settings


@lru_cache
def get_engine() -> AsyncEngine:
    settings = get_settings()
    timeout_ms = int(settings.db_statement_timeout.total_seconds() * 1000)
    return create_async_engine(
        settings.sqlalchemy_url,
        pool_pre_ping=True,
        # Each active run holds two connections for its whole life (the session lock and a
        # global run slot), so leave room for the work itself.
        pool_size=10,
        max_overflow=10,
        connect_args={"options": f"-c statement_timeout={timeout_ms}", "connect_timeout": 5},
    )


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(), expire_on_commit=False)


async def dispose_engine() -> None:
    if get_engine.cache_info().currsize:
        await get_engine().dispose()
        get_engine.cache_clear()
        get_sessionmaker.cache_clear()
