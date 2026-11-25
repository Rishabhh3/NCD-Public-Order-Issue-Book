"""Database pool, migrations and a transaction helper with safe retries."""
import asyncio
import logging
import pathlib
import random

import asyncpg

from app import config

log = logging.getLogger("ncd.db")

MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent.parent / "migrations"
MIGRATION_LOCK_ID = 74210001  # any constant; stops two instances migrating at once

_pool: asyncpg.Pool | None = None


class DatabaseUnavailable(Exception):
    """Raised when the database cannot be reached. Turned into a 503."""


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise DatabaseUnavailable()
    return _pool


def is_ready() -> bool:
    return _pool is not None


async def _migrate(conn: asyncpg.Connection) -> None:
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    await conn.execute("SELECT pg_advisory_lock($1)", MIGRATION_LOCK_ID)
    try:
        done = {r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            async with conn.transaction():
                await conn.execute(path.read_text())
                await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", path.name)
            log.info("migration applied", extra={"migration": path.name})
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", MIGRATION_LOCK_ID)


async def connect_forever() -> None:
    """Keep trying until the database is up, then migrate. Runs in the
    background so the app starts (and /healthz answers) even if the
    database is slow to wake up after a cold start."""
    global _pool
    delay = 1.0
    while True:
        try:
            p = await asyncpg.create_pool(
                config.DATABASE_URL,
                min_size=config.DB_POOL_MIN,
                max_size=config.DB_POOL_MAX,
            )
            async with p.acquire() as conn:
                await _migrate(conn)
            _pool = p
            log.info("database ready", extra={"pool_max": config.DB_POOL_MAX})
            return
        except Exception as exc:  # noqa: BLE001 - we really do want to retry on anything
            log.warning("database not ready, retrying", extra={"error": type(exc).__name__, "retry_in_s": delay})
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10.0)


async def close() -> None:
    if _pool is not None:
        await _pool.close()


async def check() -> bool:
    """Readiness: can we run a query right now?"""
    if _pool is None:
        return False
    try:
        async with asyncio.timeout(2):
            async with _pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
        return True
    except Exception:  # noqa: BLE001
        return False


# Errors where the whole transaction can simply be run again.
_RETRYABLE = (asyncpg.DeadlockDetectedError, asyncpg.SerializationError)


async def run_in_transaction(fn, *, attempts: int = 5):
    """Run fn(conn) inside one transaction. If Postgres reports a deadlock
    or serialization failure, roll back and try again (should be rare,
    because we always lock rows in the same order). Any other exception,
    including our own Decline, rolls back and is raised to the caller."""
    for attempt in range(1, attempts + 1):
        try:
            async with pool().acquire() as conn:
                async with conn.transaction():
                    return await fn(conn)
        except _RETRYABLE:
            if attempt == attempts:
                raise
            await asyncio.sleep(random.uniform(0.005, 0.05) * attempt)
        except (OSError, asyncpg.CannotConnectNowError, asyncpg.ConnectionDoesNotExistError,
                asyncpg.InterfaceError) as exc:
            raise DatabaseUnavailable() from exc
