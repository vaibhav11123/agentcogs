# Event only after failed POST

`emit_event` wrote the outbox only after the POST failed.

Fix: enqueue before POST; lost 2xx leaves a pending row for drain.

Test: `tests/test_outbox_durability.py`
