"""Outbox durability contract."""

from __future__ import annotations

import sqlite3
import time
from unittest.mock import patch

import pytest

import agentcogs.outbox as outbox
from agentcogs.outbox import OutboxDeliveryError, drain, enqueue, get_status, set_db_path


@pytest.fixture(autouse=True)
def _tmp_outbox(tmp_path):
    set_db_path(tmp_path / "outbox.db")
    yield
    outbox.clear_outbox()


def test_enqueue_before_post_probe():
    seen = {"status": None}

    def probe(event):
        with outbox._LOCK:
            conn = outbox._connect()
            row = conn.execute(
                "SELECT status FROM outbox WHERE run_id=?", (event["run_id"],)
            ).fetchone()
        seen["status"] = row[0] if row else None
        raise RuntimeError("kill after pending")

    class Cfg:
        workspace_id = "ws_a"
        endpoint = "http://localhost:8000"

    with patch("agentcogs.outbox.get_config", return_value=Cfg()):
        enqueue({"run_id": "kill-1", "workspace_id": "ws_a", "total_usd": 1})
        drain(probe)
    assert seen["status"] in {"inflight", "pending"}
    with outbox._LOCK:
        conn = outbox._connect()
        row = conn.execute("SELECT run_id, status FROM outbox WHERE run_id='kill-1'").fetchone()
    assert row is not None
    assert row[1] in {"pending", "dead", "inflight"}


def test_disk_full_propagates():
    def boom(*_a, **_k):
        raise sqlite3.OperationalError("database or disk is full")

    with patch.object(outbox, "_connect", side_effect=boom):
        with pytest.raises(sqlite3.OperationalError, match="disk"):
            enqueue({"run_id": "x", "workspace_id": "ws"})


def test_lock_retries_then_raises():
    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise sqlite3.OperationalError("database is locked")

    with patch.object(outbox, "_connect", side_effect=boom):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            enqueue({"run_id": "x", "workspace_id": "ws"})
    assert calls["n"] == 5


def test_lost_202_replays_once():
    posts = []

    def post(event):
        posts.append(event["run_id"])

    enqueue({"run_id": "lost", "workspace_id": "ws", "total_usd": 1})
    # Simulate success without delete
    with outbox._LOCK:
        conn = outbox._connect()
        conn.execute("UPDATE outbox SET status='pending', next_retry=0 WHERE run_id='lost'")
    drain(post)
    assert posts == ["lost"]
    with outbox._LOCK:
        conn = outbox._connect()
        left = conn.execute("SELECT COUNT(*) FROM outbox WHERE run_id='lost'").fetchone()[0]
    assert left == 0


def test_429_and_503_backoff():
    now = int(time.time())

    def fail429(_):
        raise OutboxDeliveryError(429)

    enqueue({"run_id": "r429", "workspace_id": "ws"})
    drain(fail429)
    with outbox._LOCK:
        conn = outbox._connect()
        row = conn.execute(
            "SELECT status, attempts, next_retry FROM outbox WHERE run_id='r429'"
        ).fetchone()
    assert row[0] == "pending"
    assert row[1] == 1
    assert row[2] >= now + 0.2
    assert row[2] <= now + 0.2 + 0.02 + 1


def test_permanent_4xx_dead():
    def fail409(_):
        raise OutboxDeliveryError(409)

    enqueue({"run_id": "r409", "workspace_id": "ws"})
    drain(fail409)
    with outbox._LOCK:
        conn = outbox._connect()
        row = conn.execute(
            "SELECT status, reason FROM outbox WHERE run_id='r409'"
        ).fetchone()
    assert row[0] == "dead"
    assert row[1] == "409"
    calls = []
    drain(lambda e: calls.append(e))
    assert calls == []


def test_eight_attempts_then_dead():
    enqueue({"run_id": "exhaust", "workspace_id": "ws"})
    posts = {"n": 0}

    def fail(_):
        posts["n"] += 1
        raise RuntimeError("down")

    for _ in range(8):
        with outbox._LOCK:
            conn = outbox._connect()
            conn.execute(
                "UPDATE outbox SET status='pending', next_retry=0 WHERE run_id='exhaust'"
            )
        drain(fail)
    assert posts["n"] == 8
    with outbox._LOCK:
        conn = outbox._connect()
        row = conn.execute(
            "SELECT status, attempts FROM outbox WHERE run_id='exhaust'"
        ).fetchone()
    assert row[0] == "dead"
    assert row[1] == 8
    posts["n"] = 0
    drain(fail)
    assert posts["n"] == 0


def test_credential_change_skips():
    enqueue({"run_id": "cred", "workspace_id": "ws_a", "total_usd": 1})
    with outbox._LOCK:
        conn = outbox._connect()
        conn.execute(
            "UPDATE outbox SET destination='http://a.example' WHERE run_id='cred'"
        )

    class Cfg:
        workspace_id = "ws_b"
        endpoint = "http://b.example"

    posts = []
    with patch("agentcogs.outbox.get_config", return_value=Cfg()):
        drain(lambda e: posts.append(e))
    assert posts == []
    with outbox._LOCK:
        conn = outbox._connect()
        row = conn.execute("SELECT status FROM outbox WHERE run_id='cred'").fetchone()
    assert row[0] == "pending"


def test_get_status_extras():
    enqueue({"run_id": "s1", "workspace_id": "ws"})
    status = get_status()
    assert "lag_sec" in status
    assert status["lag_sec"] == status["oldest_pending_age_sec"]
    assert "retry_amplification" in status
    assert "disk_bytes" in status
    assert status["disk_bytes"] >= 0
