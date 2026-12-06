.PHONY: walkthrough ci test-sdk test-backend test-admission-live

walkthrough:
	python -m examples.walkthrough.accounting
	python scripts/verify-walkthrough

test-sdk:
	pytest -q tests/

# Full backend suite. Needs DATABASE_URL + REDIS_URL (session migrate + wipe helper).
test-backend:
	cd backend && PYTHONPATH=. pytest -q tests/

# Focused live admission job (same coverage as CI admission-live).
test-admission-live:
	cd backend && PYTHONPATH=. pytest -q \
		tests/test_admission.py \
		tests/test_admission_lifecycle.py \
		tests/test_upgrade_023_to_030.py \
		tests/test_workspace_run_id.py \
		tests/test_month_replay.py \
		tests/history

ci:
	ruff check src tests backend/app
	$(MAKE) test-sdk
	$(MAKE) test-backend
	$(MAKE) walkthrough
	SKIP_TESTS=1 ./scripts/audit_before_public.sh
