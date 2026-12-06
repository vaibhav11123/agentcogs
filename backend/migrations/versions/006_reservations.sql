-- Persist admission holds so Redis can be rebuilt after loss.
CREATE TABLE IF NOT EXISTS reservations (
    workspace_id    UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    run_id          UUID NOT NULL,
    customer_id     UUID NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    estimate_micro  BIGINT NOT NULL,
    state           TEXT NOT NULL
                    CHECK (state IN ('reserved', 'executing', 'settled', 'released', 'uncertain')),
    fence           BIGINT NOT NULL DEFAULT 1,
    month           DATE NOT NULL,
    lease_until     TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    overshoot_micro BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace_id, run_id)
);

CREATE INDEX IF NOT EXISTS idx_reservations_ws_state
    ON reservations (workspace_id, state);

CREATE INDEX IF NOT EXISTS idx_reservations_lease
    ON reservations (lease_until)
    WHERE state IN ('reserved', 'executing');
