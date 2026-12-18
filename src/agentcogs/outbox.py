"""Local SQLite outbox for offline-safe cost event delivery.

Pattern: write locally first, retry on next run().
The lock covers the SQLite claim only. The HTTP call runs after it is released.
"""
from __future__ import annotations

import json
import pathlib
import random
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import get_config

_DB_PATH = pathlib.Path.home() / ".agentcogs" / "outbox.db"
_LOCK = threading.Lock()
_MAX_ATTEMPTS = 8
_LEASE_SECONDS = 2
_CONN: sqlite3.Connection | None = None
_CONN_PATH: pathlib.Path | None = None

_PERMANENT_HTTP = {400, 401, 403, 404, 409, 422}
_RETRY_HTTP = {429, 503}


class OutboxDeliveryError(Exception):
    def __init__(self, status_code: int, message: str = ""):
        self.status_code = int(status_code)
        super().__init__(message or str(status_code))


def _connect() -> sqlite3.Connection:
    global _CONN, _CONN_PATH
    if _CONN is not None and _CONN_PATH == _DB_PATH:
        return _CONN
    if _CONN is not None:
        _CONN.close()
        _CONN = None
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            conn = sqlite3.connect(
                str(_DB_PATH), timeout=5.0, isolation_level=None, check_same_thread=False
            )
            break
        except sqlite3.OperationalError as exc:
            last_err = exc
            text = str(exc).lower()
            if "disk" in text or "full" in text:
                raise
            if "locked" in text or "busy" in text:
                time.sleep(0.02 * (attempt + 1))
                continue
            raise
    else:
        assert last_err is not None
        raise last_err
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS outbox (
            run_id      TEXT NOT NULL,
            payload     TEXT NOT NULL,
            attempts    INTEGER NOT NULL DEFAULT 0,
            next_retry  INTEGER NOT NULL DEFAULT 0,
            created_at  INTEGER NOT NULL,
            status      TEXT NOT NULL DEFAULT 'pending',
            workspace_id TEXT NOT NULL DEFAULT '',
            destination TEXT NOT NULL DEFAULT '',
            reason      TEXT,
            PRIMARY KEY (workspace_id, run_id)
        )
        """
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(outbox)").fetchall()}
    if "status" not in cols:
        conn.execute("ALTER TABLE outbox ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
        cols.add("status")
    if "workspace_id" not in cols:
        conn.execute("ALTER TABLE outbox ADD COLUMN workspace_id TEXT NOT NULL DEFAULT ''")
        cols.add("workspace_id")
    if "destination" not in cols:
        conn.execute("ALTER TABLE outbox ADD COLUMN destination TEXT NOT NULL DEFAULT ''")
        cols.add("destination")
    if "reason" not in cols:
        conn.execute("ALTER TABLE outbox ADD COLUMN reason TEXT")
        cols.add("reason")
    # Legacy tables used run_id PRIMARY KEY. Migrate in place to (workspace_id, run_id).
    create_sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='outbox'"
    ).fetchone()
    ddl = " ".join((create_sql[0] or "").upper().split()) if create_sql else ""
    if ddl and "PRIMARY KEY (WORKSPACE_ID, RUN_ID)" not in ddl:
        conn.execute("ALTER TABLE outbox RENAME TO outbox_legacy_pk")
        conn.execute(
            """
            CREATE TABLE outbox (
                run_id      TEXT NOT NULL,
                payload     TEXT NOT NULL,
                attempts    INTEGER NOT NULL DEFAULT 0,
                next_retry  INTEGER NOT NULL DEFAULT 0,
                created_at  INTEGER NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                workspace_id TEXT NOT NULL DEFAULT '',
                destination TEXT NOT NULL DEFAULT '',
                reason      TEXT,
                PRIMARY KEY (workspace_id, run_id)
            )
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO outbox
              (run_id, payload, attempts, next_retry, created_at, status,
               workspace_id, destination, reason)
            SELECT run_id, payload, attempts, next_retry, created_at,
                   COALESCE(status, 'pending'),
                   COALESCE(workspace_id, ''),
                   COALESCE(destination, ''),
                   reason
            FROM outbox_legacy_pk
            """
        )
        conn.execute("DROP TABLE outbox_legacy_pk")
    _CONN = conn
    _CONN_PATH = _DB_PATH
    return conn


def set_db_path(path: pathlib.Path | str) -> None:
    """Test helper: point the outbox at a temporary file."""
    global _DB_PATH, _CONN, _CONN_PATH
    with _LOCK:
        if _CONN is not None:
            _CONN.close()
            _CONN = None
            _CONN_PATH = None
        _DB_PATH = pathlib.Path(path)


def _cfg_or_defaults():
    try:
        return get_config()
    except Exception:
        return _ConfigShim()


class _ConfigShim:
    workspace_id = ""
    endpoint = "http://localhost:8000"


def enqueue(event: dict, destination: Optional[str] = None) -> None:
    cfg = _cfg_or_defaults()
    workspace_id = str(event.get("workspace_id") or cfg.workspace_id or "")
    dest = destination if destination is not None else str(getattr(cfg, "endpoint", "") or "")
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            with _LOCK:
                conn = _connect()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO outbox
                      (workspace_id, run_id, payload, created_at, status, destination)
                    VALUES (?,?,?,?, 'pending', ?)
                    """,
                    (
                        workspace_id,
                        event["run_id"],
                        json.dumps(event),
                        int(time.time()),
                        dest,
                    ),
                )
            return
        except sqlite3.OperationalError as exc:
            last_err = exc
            text = str(exc).lower()
            if "disk" in text or "full" in text:
                raise
            if "locked" in text or "busy" in text:
                time.sleep(0.02 * (attempt + 1))
                continue
            raise
    assert last_err is not None
    raise last_err


def mark_delivered(workspace_id: str, run_id: str) -> None:
    with _LOCK:
        conn = _connect()
        conn.execute(
            "DELETE FROM outbox WHERE workspace_id=? AND run_id=?",
            (workspace_id, run_id),
        )


def drain(post_fn: Callable[[dict], None], max_items: int = 50) -> Tuple[int, int]:
    """Try to deliver queued events. Returns (succeeded, failed)."""
    now = int(time.time())
    cfg = _cfg_or_defaults()
    current_ws = str(cfg.workspace_id or "")
    current_dest = str(getattr(cfg, "endpoint", "") or "")
    claimed: List[Tuple[str, str, str, int, str]] = []
    with _LOCK:
        conn = _connect()
        conn.execute(
            "UPDATE outbox SET status='pending' WHERE status='inflight' AND next_retry <= ?",
            (now,),
        )
        rows = conn.execute(
            """
            SELECT workspace_id, run_id, payload, attempts, destination FROM outbox
            WHERE status = 'pending' AND attempts < ? AND next_retry <= ?
            ORDER BY created_at LIMIT ?
            """,
            (_MAX_ATTEMPTS, now, max_items),
        ).fetchall()
        lease = now + _LEASE_SECONDS
        for workspace_id, run_id, payload, attempts, destination in rows:
            # Empty workspace matches anything unconfigured; otherwise require match.
            if current_ws and workspace_id and workspace_id != current_ws:
                continue
            if current_dest and destination and destination != current_dest:
                continue
            updated = conn.execute(
                """
                UPDATE outbox SET status='inflight', next_retry=?
                WHERE workspace_id=? AND run_id=? AND status='pending'
                """,
                (lease, workspace_id, run_id),
            )
            if updated.rowcount:
                claimed.append((workspace_id, run_id, payload, attempts, destination))

    sent = failed = 0
    finished: List[Tuple[str, str, bool, int, Optional[int], Optional[str]]] = []
    for workspace_id, run_id, payload, attempts, destination in claimed:
        try:
            post_fn(json.loads(payload))
            finished.append((workspace_id, run_id, True, attempts, None, None))
            sent += 1
        except OutboxDeliveryError as exc:
            finished.append(
                (workspace_id, run_id, False, attempts, exc.status_code, str(exc))
            )
            failed += 1
        except Exception as exc:
            status = getattr(exc, "response", None)
            code = None
            if status is not None:
                code = getattr(status, "status_code", None)
            finished.append((workspace_id, run_id, False, attempts, code, str(exc)))
            failed += 1

    if finished:
        with _LOCK:
            conn = _connect()
            for workspace_id, run_id, ok, attempts, code, reason in finished:
                if ok:
                    conn.execute(
                        "DELETE FROM outbox WHERE workspace_id=? AND run_id=? AND status='inflight'",
                        (workspace_id, run_id),
                    )
                    continue
                new_attempts = attempts + 1
                if code in _PERMANENT_HTTP:
                    # Keep what the server said. A bare status code hides the one
                    # thing the caller can act on: a 422 on ts is a clock problem.
                    # A bare-code failure (reason equal to the code, or empty)
                    # stays bare; only a real server message is appended.
                    detail = f"{code}: {reason}" if reason and reason != str(code) else str(code)
                    conn.execute(
                        """
                        UPDATE outbox SET attempts=?, status='dead', reason=?
                        WHERE workspace_id=? AND run_id=? AND status='inflight'
                        """,
                        (new_attempts, detail[:500], workspace_id, run_id),
                    )
                    continue
                if new_attempts >= _MAX_ATTEMPTS:
                    conn.execute(
                        """
                        UPDATE outbox SET attempts=?, status='dead', reason=?
                        WHERE workspace_id=? AND run_id=? AND status='inflight'
                        """,
                        (new_attempts, reason or "exhausted", workspace_id, run_id),
                    )
                    continue
                if code in _RETRY_HTTP or code is None:
                    base = min(0.2 * (2 ** (new_attempts - 1)), 30.0)
                    delay = base + random.uniform(0, 0.02)
                    conn.execute(
                        """
                        UPDATE outbox SET attempts=?, status='pending', next_retry=?, reason=?
                        WHERE workspace_id=? AND run_id=? AND status='inflight'
                        """,
                        (new_attempts, float(now) + delay, reason, workspace_id, run_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE outbox SET attempts=?, status='dead', reason=?
                        WHERE workspace_id=? AND run_id=? AND status='inflight'
                        """,
                        (new_attempts, str(code or reason), workspace_id, run_id),
                    )
    return sent, failed


def outbox_size() -> int:
    return int(get_status()["pending"])


def backlog() -> Dict[str, int]:
    with _LOCK:
        conn = _connect()
        rows = conn.execute("SELECT status, COUNT(*) FROM outbox GROUP BY status").fetchall()
    counts = {status: int(count) for status, count in rows}
    pending = counts.get("pending", 0)
    inflight = counts.get("inflight", 0)
    return {"pending": pending, "inflight": inflight, "queued": pending + inflight}


def clear_outbox() -> None:
    with _LOCK:
        conn = _connect()
        conn.execute("DELETE FROM outbox")


def dead_reasons(limit: int = 5) -> List[Dict[str, Any]]:
    """Why events were dropped. A permanent failure is not retried, so this is
    the only place the caller learns the server refused it and why."""
    with _LOCK:
        conn = _connect()
        rows = conn.execute(
            """
            SELECT run_id, reason, attempts, created_at FROM outbox
            WHERE status='dead' ORDER BY created_at DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
    return [
        {"run_id": row[0], "reason": row[1], "attempts": row[2], "created_at": row[3]}
        for row in rows
    ]


def get_status() -> Dict[str, Any]:

    with _LOCK:
        conn = _connect()
        pending = conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE status='pending'"
        ).fetchone()[0]
        dead = conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE status='dead'"
        ).fetchone()[0]
        oldest = conn.execute(
            "SELECT MIN(created_at) FROM outbox WHERE status='pending'"
        ).fetchone()[0]
        retry_amp = conn.execute(
            "SELECT COALESCE(SUM(attempts), 0) FROM outbox"
        ).fetchone()[0]
    age = int(time.time()) - int(oldest) if oldest else 0
    try:
        disk_bytes = _DB_PATH.stat().st_size if _DB_PATH.exists() else 0
    except OSError:
        disk_bytes = 0
    return {
        "pending": pending,
        "dead": dead,
        "dead_reasons": dead_reasons(),
        "oldest_pending_age_sec": age,
        "lag_sec": age,
        "retry_amplification": int(retry_amp),
        "disk_bytes": int(disk_bytes),
    }
