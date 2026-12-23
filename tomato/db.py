"""Database connection pool.

A "pool" keeps a few open connections to Postgres and lends them out. Opening a
new connection for every request is slow (a network round trip plus login), so
reusing them keeps the gateway fast.
"""

from pathlib import Path

import asyncpg

SCHEMA_FILES = Path(__file__).resolve().parent.parent / "db"


async def create_pool(database_url: str, ready: int = 1) -> asyncpg.Pool:
    """`ready` connections are opened at once. The rest (up to 10) follow when they are needed."""
    return await asyncpg.create_pool(database_url, min_size=ready, max_size=10)


async def apply_schema(pool: asyncpg.Pool, file: str = "schema.sql") -> None:
    """Create tables if they don't exist yet.

    An advisory lock makes sure that when two services start at the same time,
    only one of them runs the schema file, and the other waits.
    """
    sql = (SCHEMA_FILES / file).read_text()
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock(424242)")
        try:
            await conn.execute(sql)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(424242)")
