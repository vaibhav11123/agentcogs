.PHONY: walkthrough ci test-sdk test-backend test-admission-live

walkthrough:
	python -m examples.walkthrough.accounting
	python scripts/verify-walkthrough

test-sdk:
	pytest -q tests/

# Mocked + self-contained DROP SCHEMA tests. Live admission suites run separately.
test-backend:
	cd backend && PYTHONPATH=. pytest -q tests/ \
		--ignore=tests/history \
		--ignore=tests/test_admission_lifecycle.py \
		--ignore=tests/test_upgrade_023_to_030.py \
		--ignore=tests/test_workspace_run_id.py \
		--ignore=tests/test_month_replay.py

# Needs migrated Postgres + Redis (same set as CI admission-live).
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
