"""Exclusive schema wipe + migrate helpers for live Postgres tests.

DROP SCHEMA hangs when another test left a pool open on the same database.
Terminate those backends first, under an advisory lock, then rebuild.
"""

from __future__ import annotations

from pathlib import Path

import asyncpg

VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
_LOCK_KEY = 870_314_001
_ALREADY = (
    asyncpg.exceptions.DuplicateTableError,
    asyncpg.exceptions.DuplicateObjectError,
    asyncpg.exceptions.UniqueViolationError,
)


async def ensure_migrated(conn) -> None:
    """Apply missing SQL without wiping. Safe on compose-preseeded DBs."""
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            filename TEXT PRIMARY KEY,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    for path in sorted(VERSIONS.glob("*.sql")):
        name = path.name
        if await conn.fetchval(
            "SELECT 1 FROM schema_migrations WHERE filename = $1", name
        ):
            continue
        try:
            async with conn.transaction():
                await conn.execute(path.read_text())
                await conn.execute(
                    "INSERT INTO schema_migrations (filename) VALUES ($1)", name
                )
        except _ALREADY:
            await conn.execute(
                """
                INSERT INTO schema_migrations (filename) VALUES ($1)
                ON CONFLICT DO NOTHING
                """,
                name,
            )


async def wipe_public(conn) -> None:
    await conn.execute("SELECT pg_advisory_lock($1)", _LOCK_KEY)
    try:
        await conn.execute(
            """
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND pid <> pg_backend_pid()
              AND backend_type = 'client backend'
            """
        )
        await conn.execute("DROP SCHEMA public CASCADE")
        await conn.execute("CREATE SCHEMA public")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
        for path in sorted(VERSIONS.glob("*.sql")):
            await conn.execute(path.read_text())
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        for path in sorted(VERSIONS.glob("*.sql")):
            await conn.execute(
                """
                INSERT INTO schema_migrations (filename) VALUES ($1)
                ON CONFLICT DO NOTHING
                """,
                path.name,
            )
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", _LOCK_KEY)
