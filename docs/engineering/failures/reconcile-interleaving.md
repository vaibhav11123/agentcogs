# Reconcile interleaving

A newer settle must not be overwritten by an older receipt sum.

Fix: compare-and-set in `backend/app/jobs/reconcile.py`.

Test: `backend/tests/test_reconcile.py`
