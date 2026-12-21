from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def make_engine(url: str, pool_size: int = 20, idle_in_transaction_timeout_ms: int = 30_000) -> AsyncEngine:
    # READ COMMITTED (Postgres default) is enough: every money mutation is a single
    # conditional UPDATE that re-checks its WHERE clause after acquiring the row lock.
    return create_async_engine(
        url,
        pool_size=pool_size,
        max_overflow=pool_size,
        pool_pre_ping=True,
        # A request killed mid-transaction must not keep row locks forever.
        connect_args={"server_settings": {"idle_in_transaction_session_timeout": str(idle_in_transaction_timeout_ms)}},
    )


async def apply_schema(engine: AsyncEngine) -> None:
    sql = SCHEMA_PATH.read_text()
    async with engine.begin() as conn:
        # Serialise schema application across concurrently starting instances.
        await conn.execute(text("SELECT pg_advisory_xact_lock(424242)"))
        raw = await conn.get_raw_connection()
        await raw.driver_connection.execute(sql)
