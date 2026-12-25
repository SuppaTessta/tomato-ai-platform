"""Database connection pool.

A "pool" keeps a few open connections to Postgres and lends them out. Opening a
new connection for every request is slow (a network round trip plus login), so
reusing them keeps the gateway fast.
"""

import hashlib
from pathlib import Path

import asyncpg

SCHEMA_FILES = Path(__file__).resolve().parent.parent / "db"

# What asyncpg raises when Postgres can't be reached, restarts, is full, or doesn't answer in time.
# (TimeoutError and ConnectionError are kinds of OSError.)
DATABASE_AWAY = (
    OSError,
    asyncpg.InterfaceError,
    asyncpg.PostgresConnectionError,
    asyncpg.OperatorInterventionError,
    asyncpg.InsufficientResourcesError,
)
SCHEMA_PATIENCE_S = 120


async def create_pool(database_url: str, ready: int = 1, patience_s: float | None = None) -> asyncpg.Pool:
    """`ready` connections are opened at once. The rest (up to 10) follow when they are needed.
    `patience_s`: the longest that one question may take."""
    return await asyncpg.create_pool(database_url, min_size=ready, max_size=10, command_timeout=patience_s)


async def apply_schema(pool: asyncpg.Pool, file: str = "schema.sql") -> None:
    """Creates the tables, or brings them up to date. If two services start at the same time, one of them
    does it and the other one waits (that is what the lock is for).

    The file is only run if it has changed. All its steps could be repeated without harm, but an "ALTER
    TABLE" locks the table even if there is nothing to do, and customers would have to wait at every start.
    """
    sql = (SCHEMA_FILES / file).read_text()
    fingerprint = hashlib.sha256(sql.encode()).hexdigest()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(424242)", timeout=SCHEMA_PATIENCE_S)
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS applied_schemas (file text PRIMARY KEY, fingerprint text NOT NULL)"
        )
        if await conn.fetchval("SELECT fingerprint FROM applied_schemas WHERE file = $1", file) == fingerprint:
            return
        await conn.execute(sql, timeout=SCHEMA_PATIENCE_S)
        await conn.execute(
            """INSERT INTO applied_schemas VALUES ($1, $2)
                              ON CONFLICT (file) DO UPDATE SET fingerprint = excluded.fingerprint""",
            file,
            fingerprint,
        )
