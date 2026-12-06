# Replay moved the month

Duplicate settle used the replay timestamp for the Redis month key.

Fix: settle from stored `cost_events.ts` / `ledger_facts.event_time`.

Test: `backend/tests/test_month_replay.py::test_inv04_february_replay_keeps_january`
