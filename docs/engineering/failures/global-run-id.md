# Global cost_events id

`cost_events.id` alone blocked a second workspace from inserting the same run id.

Fix: primary key `(workspace_id, id)` in `007_workspace_run_key.sql`.

Test: `backend/tests/test_workspace_run_id.py::test_inv02_two_workspaces_one_run_id`
