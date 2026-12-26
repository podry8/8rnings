-- Every stored value hangs off a fetch, which carries its source and time.
CREATE TABLE fetches (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  request TEXT NOT NULL,
  fetched_at TEXT NOT NULL CHECK (fetched_at GLOB '????-??-??T??:??:??.??????Z'),
  error TEXT
);

CREATE TABLE earnings_events (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  fiscal_year INTEGER NOT NULL,
  fiscal_quarter INTEGER NOT NULL,
  UNIQUE (ticker, fiscal_year, fiscal_quarter)
);

-- One row per report per day: what the calendar said on that day.
CREATE TABLE calendar_snapshots (
  id INTEGER PRIMARY KEY,
  event_id INTEGER NOT NULL REFERENCES earnings_events(id),
  fetch_id INTEGER NOT NULL REFERENCES fetches(id),
  report_date TEXT NOT NULL,
  timing TEXT NOT NULL CHECK (timing IN ('bmo','amc','dmh','unknown')),
  already_reported INTEGER NOT NULL CHECK (already_reported IN (0,1)),
  eps_estimate REAL,
  revenue_estimate REAL
);
CREATE INDEX calendar_event ON calendar_snapshots(event_id, fetch_id);

-- available_at <= fetched_at (trigger below) keeps out half-finished sessions.
CREATE TABLE daily_bars (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  session TEXT NOT NULL,
  fetch_id INTEGER NOT NULL REFERENCES fetches(id),
  available_at TEXT NOT NULL,
  open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
  volume REAL NOT NULL
);
CREATE INDEX bars_ticker ON daily_bars(ticker, session, fetch_id);
CREATE TRIGGER daily_bars_finished BEFORE INSERT ON daily_bars
WHEN NEW.available_at > (SELECT fetched_at FROM fetches WHERE id = NEW.fetch_id)
BEGIN SELECT RAISE(ABORT, 'bar is from an unfinished session'); END;

CREATE TABLE quote_snapshots (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  fetch_id INTEGER NOT NULL REFERENCES fetches(id),
  price REAL,
  price_at TEXT,
  missing_reason TEXT,
  CHECK ((price IS NULL) = (missing_reason IS NOT NULL))
);
CREATE INDEX quotes_ticker ON quote_snapshots(ticker, fetch_id);

CREATE TABLE option_snapshots (
  id INTEGER PRIMARY KEY,
  event_id INTEGER NOT NULL REFERENCES earnings_events(id),
  fetch_id INTEGER NOT NULL REFERENCES fetches(id),
  reaction_session TEXT NOT NULL,
  has_options INTEGER CHECK (has_options IN (0,1)),
  spot REAL, expiry TEXT, strike REAL,
  call_bid REAL, call_ask REAL, put_bid REAL, put_ask REAL,
  implied_move REAL,
  missing_reason TEXT,
  CHECK ((implied_move IS NULL) = (missing_reason IS NOT NULL))
);
CREATE INDEX options_event ON option_snapshots(event_id, fetch_id);

CREATE TABLE model_versions (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL,
  params_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE predictions (
  id INTEGER PRIMARY KEY,
  event_id INTEGER NOT NULL REFERENCES earnings_events(id),
  model_version_id INTEGER NOT NULL REFERENCES model_versions(id),
  report_date TEXT NOT NULL,
  timing TEXT NOT NULL CHECK (timing IN ('bmo','amc')),
  entry_session TEXT NOT NULL,
  reaction_session TEXT NOT NULL,
  cutoff_at TEXT NOT NULL,
  entry_close_at TEXT NOT NULL,
  locked_at TEXT NOT NULL,
  probability REAL CHECK (probability BETWEEN 0 AND 1),
  missing_reason TEXT,
  known_results INTEGER NOT NULL,
  experimental INTEGER NOT NULL CHECK (experimental IN (0,1)),
  inputs_json TEXT NOT NULL CHECK (json_valid(inputs_json)),
  prev_hash TEXT NOT NULL,
  row_hash TEXT NOT NULL UNIQUE,
  UNIQUE (event_id, reaction_session, model_version_id),
  CHECK ((probability IS NULL) = (missing_reason IS NOT NULL)),
  -- A prediction saved after the close could already know the report.
  CHECK (locked_at >= cutoff_at AND locked_at < entry_close_at)
);

-- The database itself refuses inputs from after the cutoff.
CREATE TRIGGER predictions_no_future_inputs BEFORE INSERT ON predictions
WHEN EXISTS (
  SELECT 1 FROM json_each(NEW.inputs_json) j
  WHERE json_extract(j.value, '$.fetched_at') > NEW.cutoff_at
     OR json_extract(j.value, '$.available_at') > NEW.cutoff_at
     OR (json_extract(j.value, '$.value') IS NOT NULL
         AND (json_extract(j.value, '$.fetched_at') IS NULL
              OR json_extract(j.value, '$.available_at') IS NULL
              OR json_extract(j.value, '$.source') IS NULL)))
BEGIN SELECT RAISE(ABORT, 'input is newer than the cutoff or has no source and time'); END;

-- Reports that got no prediction, and why. Keeps coverage honest.
CREATE TABLE prediction_skips (
  id INTEGER PRIMARY KEY,
  event_id INTEGER NOT NULL REFERENCES earnings_events(id),
  entry_session TEXT NOT NULL,
  reason TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  UNIQUE (event_id, entry_session)
);

-- Filled from step 3 on. The two moves are separate rows, never mixed.
CREATE TABLE outcomes (
  id INTEGER PRIMARY KEY,
  event_id INTEGER NOT NULL REFERENCES earnings_events(id),
  kind TEXT NOT NULL CHECK (kind IN ('opening_gap','close_to_close')),
  reaction_session TEXT NOT NULL,
  start_price REAL NOT NULL,
  end_price REAL NOT NULL,
  move REAL NOT NULL,
  fetch_id INTEGER NOT NULL REFERENCES fetches(id),
  available_at TEXT NOT NULL,
  UNIQUE (event_id, kind)
);

CREATE TABLE job_runs (
  id INTEGER PRIMARY KEY,
  job TEXT NOT NULL,
  session TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ok','partial','failed')),
  detail TEXT NOT NULL
);

INSERT INTO model_versions (name, kind, params_json, created_at)
VALUES ('up-share-baseline-v1', 'up_share', '{}', strftime('%Y-%m-%dT%H:%M:%f000Z','now'));
