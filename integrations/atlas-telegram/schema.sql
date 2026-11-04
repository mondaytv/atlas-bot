CREATE TABLE IF NOT EXISTS observer_state (
  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
  revision TEXT NOT NULL,
  snapshot TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journal (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  message TEXT NOT NULL,
  notify INTEGER NOT NULL DEFAULT 0,
  delivered_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt INTEGER NOT NULL DEFAULT 0,
  lease_until INTEGER NOT NULL DEFAULT 0,
  lease_token TEXT,
  last_error TEXT,
  last_http_status INTEGER
);
CREATE INDEX IF NOT EXISTS journal_time ON journal(observed_at DESC);
CREATE INDEX IF NOT EXISTS journal_pending ON journal(notify, delivered_at, next_attempt);
