-- cost_events primary key becomes (workspace_id, id). anomalies follow.
DO $$
BEGIN
  IF EXISTS (
    SELECT 1
    FROM pg_constraint
    WHERE conrelid = 'cost_events'::regclass
      AND contype = 'p'
      AND pg_get_constraintdef(oid) NOT LIKE '%workspace_id%'
  ) THEN
    ALTER TABLE anomalies DROP CONSTRAINT IF EXISTS anomalies_cost_event_id_fkey;
    ALTER TABLE cost_events DROP CONSTRAINT cost_events_pkey;
    ALTER TABLE cost_events ADD PRIMARY KEY (workspace_id, id);
    ALTER TABLE anomalies
      ADD CONSTRAINT anomalies_cost_event_fkey
      FOREIGN KEY (workspace_id, cost_event_id)
      REFERENCES cost_events (workspace_id, id);
  END IF;
END $$;
