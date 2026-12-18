"""A refused event must say why it was refused.

The server rejects a ``ts`` more than five minutes in the future with HTTP 422 and
a precise message: "Value error, ts is more than 5 minutes in the future". The
outbox treats 422 as permanent, so the event is never retried - which is right -
but it used to record the reason as the bare string "422", throwing away the one
sentence the caller can act on. A client whose clock had drifted an hour saw a
dead-event count and nothing else.
"""

from __future__ import annotations

import pytest

from agentcogs import outbox


SERVER_MESSAGE = (
    '{"detail":[{"type":"value_error","loc":["body","ts"],'
    '"msg":"Value error, ts is more than 5 minutes in the future"}]}'
)


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "_DB_PATH", tmp_path / "outbox.db")
    outbox.clear_outbox()
    yield
    outbox.clear_outbox()


def _enqueue(run_id="run-future"):
    outbox.enqueue(
        {
            "run_id": run_id,
            "customer_id": "cust",
            "workspace_id": "ws-1",
            "payload": {"total_usd": 0.001},
        }
    )


def test_permanent_failure_keeps_the_server_message(store):
    _enqueue()

    def refuse(_event):
        raise outbox.OutboxDeliveryError(422, SERVER_MESSAGE)

    outbox.drain(refuse)
    status = outbox.get_status()
    assert status["dead"] == 1
    reasons = status["dead_reasons"]
    assert reasons and "5 minutes in the future" in reasons[0]["reason"], (
        "the reason for a dead event must carry what the server said, not just the status code"
    )
    assert reasons[0]["reason"].startswith("422:")


def test_a_dead_event_is_not_retried(store):
    _enqueue()
    calls = []

    def refuse(_event):
        calls.append(1)
        raise outbox.OutboxDeliveryError(422, SERVER_MESSAGE)

    outbox.drain(refuse)
    outbox.drain(refuse)
    assert len(calls) == 1, "a 422 must not be retried"


def test_dead_reasons_is_bounded(store):
    for index in range(8):
        _enqueue(f"run-{index}")

    def refuse(_event):
        raise outbox.OutboxDeliveryError(422, SERVER_MESSAGE)

    outbox.drain(refuse, max_items=50)
    assert len(outbox.dead_reasons(limit=3)) == 3


def test_bare_code_message_stays_bare(store):
    """A failure that carries only its status code must not become "409: 409".

    This is the regression the CI run of 19 Dec caught: the first version of the
    fix prefixed the code onto a message that was already just the code, and
    tests/test_outbox_durability.py::test_permanent_4xx_dead went red.
    """
    _enqueue("run-bare")

    def refuse(_event):
        raise outbox.OutboxDeliveryError(409)

    outbox.drain(refuse)
    reasons = outbox.get_status()["dead_reasons"]
    assert reasons[0]["reason"] == "409"

