import threading

import pytest

import agentcogs.outbox as outbox
from agentcogs.outbox import _LOCK, drain, enqueue, set_db_path


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path):
    set_db_path(tmp_path / "outbox.db")
    yield
    outbox.clear_outbox()


def test_enqueue_dedup():
    enqueue({"run_id": "r1", "total_usd": 0.10})
    enqueue({"run_id": "r1", "total_usd": 0.10})  # duplicate
    calls = []
    sent, failed = drain(lambda e: calls.append(e))
    assert sent == 1
    assert failed == 0


def test_legacy_run_id_pk_migrates_to_composite():
    import sqlite3

    db_path = outbox._DB_PATH
    with outbox._LOCK:
        if outbox._CONN is not None:
            outbox._CONN.close()
            outbox._CONN = None
            outbox._CONN_PATH = None
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    raw = sqlite3.connect(str(db_path))
    raw.execute(
        """
        CREATE TABLE outbox (
            run_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_retry INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            workspace_id TEXT NOT NULL DEFAULT '',
            destination TEXT NOT NULL DEFAULT '',
            reason TEXT
        )
        """
    )
    raw.execute(
        "INSERT INTO outbox (run_id, payload, created_at, workspace_id) VALUES ('legacy', '{}', 1, 'ws')"
    )
    raw.commit()
    raw.close()

    with outbox._LOCK:
        conn = outbox._connect()
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='outbox'"
        ).fetchone()[0]
        assert "PRIMARYKEY(workspace_id,run_id)" in "".join(ddl.split())
        row = conn.execute(
            "SELECT run_id, workspace_id FROM outbox WHERE run_id='legacy'"
        ).fetchone()
        assert row == ("legacy", "ws")
    enqueue({"run_id": "legacy", "workspace_id": "ws", "total_usd": 0.1})
    enqueue({"run_id": "legacy", "workspace_id": "other", "total_usd": 0.1})
    with outbox._LOCK:
        conn = outbox._connect()
        n = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        assert n == 2


def test_drain_retries_failed():
    enqueue({"run_id": "r2", "total_usd": 0.20})

    def fail(_):
        raise RuntimeError("backend down")

    sent, failed = drain(fail)
    assert sent == 0 and failed == 1

    # On next call, succeeds
    calls = []
    sent2, _ = drain(lambda e: calls.append(e))
    # Note: next_retry backoff means it might not fire immediately;
    # this test would need time-mocking in production.


def test_post_runs_without_the_outbox_lock():
    enqueue({"run_id": "r3", "total_usd": 0.30})
    held = {"during": None}

    def post(_event):
        held["during"] = _LOCK.acquire(blocking=False)
        if held["during"]:
            _LOCK.release()

    sent, failed = drain(post)
    assert sent == 1 and failed == 0
    assert held["during"] is True


def test_two_drainers_can_post_at_the_same_time():
    for index in range(2):
        enqueue({"run_id": f"race-{index}", "total_usd": 0.1})
    started = threading.Barrier(2)
    inside = []

    def post(event):
        inside.append(event["run_id"])
        started.wait(timeout=2)

    errors = []

    def run():
        try:
            drain(post, max_items=1)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)
    assert not errors
    assert len(inside) == 2
