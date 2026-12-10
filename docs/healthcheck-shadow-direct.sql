-- Stores only the latest complete validation snapshot; never published.
CREATE TABLE healthcheck_shadow_latest (
  row_number INTEGER PRIMARY KEY CHECK (row_number BETWEEN 1 AND 32),
  run_number INTEGER NOT NULL CHECK (run_number > 0),
  attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
  batch_id TEXT NOT NULL,
  payload TEXT NOT NULL CHECK (json_valid(payload))
);
