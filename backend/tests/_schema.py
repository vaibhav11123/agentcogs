"""Exclusive schema wipe for live Postgres tests.

DROP SCHEMA hangs when another test left a pool open on the same database.
Terminate those backends first, under an advisory lock, then rebuild.
"""

from __future__ import annotations

from pathlib import Path

VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"
_LOCK_KEY = 870_314_001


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
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", _LOCK_KEY)
