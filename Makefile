.PHONY: walkthrough ci

walkthrough:
	python -m examples.walkthrough.accounting

ci:
	ruff check src tests backend/app
	pytest -q tests/
	cd backend && PYTHONPATH=. pytest -q tests/
	python scripts/verify-walkthrough
	./scripts/audit_before_public.sh
