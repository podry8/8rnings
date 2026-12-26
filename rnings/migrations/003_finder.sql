-- Stock Finder: which model spoke, what it said, and what happened. All three are add-only.
CREATE TABLE finder_models (
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  data_session TEXT NOT NULL,       -- newest prices the model could see
  model_json TEXT NOT NULL CHECK (json_valid(model_json)),
  backtest_json TEXT NOT NULL CHECK (json_valid(backtest_json))
);

CREATE TABLE finder_predictions (
  id INTEGER PRIMARY KEY,
  model_id INTEGER NOT NULL REFERENCES finder_models(id),
  ticker TEXT NOT NULL,
  signal_session TEXT NOT NULL,     -- signals known after this close
  entry_session TEXT NOT NULL,      -- measured from this close
  exit_session TEXT NOT NULL,       -- to this close, 20 trading days later
  entry_close_at TEXT NOT NULL,
  logged_at TEXT NOT NULL,
  chance REAL NOT NULL CHECK (chance BETWEEN 0 AND 1),  -- of beating SPY
  side TEXT NOT NULL CHECK (side IN ('up','down')),
  status TEXT NOT NULL CHECK (status IN ('signal','no_edge','not_enough_data')),
  hit_rate REAL, cases INTEGER NOT NULL, case_days INTEGER NOT NULL,
  completeness REAL NOT NULL,
  details_json TEXT NOT NULL CHECK (json_valid(details_json)),
  UNIQUE (ticker, signal_session),
  -- Logged later, a prediction could already know part of the outcome.
  CHECK (logged_at < entry_close_at)
);
CREATE INDEX finder_predictions_session ON finder_predictions(signal_session, status);
CREATE INDEX finder_predictions_exit ON finder_predictions(exit_session);

CREATE TABLE finder_outcomes (
  id INTEGER PRIMARY KEY,
  prediction_id INTEGER NOT NULL UNIQUE REFERENCES finder_predictions(id),
  stock_return REAL NOT NULL,
  spy_return REAL NOT NULL,
  beat INTEGER NOT NULL CHECK (beat IN (0,1)),
  price_source TEXT NOT NULL,
  price_fetched_at TEXT NOT NULL,
  scored_at TEXT NOT NULL
);
