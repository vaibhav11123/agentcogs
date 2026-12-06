# Shared preflight hold

Concurrent GET budget paths reserved under the constant `preflight`. Fix: `POST /v1/admissions` under `run_id`.

Test: `backend/tests/test_admission_lifecycle.py::test_two_estimates_past_cap_one_busy`
