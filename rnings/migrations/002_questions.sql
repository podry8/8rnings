-- One complete look-up of a company's past, saved as a set. All prices in a
-- set come from the same download, so a later split cannot mix scales.
CREATE TABLE histories (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  fetch_id INTEGER NOT NULL REFERENCES fetches(id),
  sic TEXT,
  sector_etf TEXT,
  problems TEXT NOT NULL
);
CREATE INDEX histories_ticker ON histories(ticker, fetch_id);

CREATE TABLE past_reports (
  id INTEGER PRIMARY KEY,
  history_id INTEGER NOT NULL REFERENCES histories(id),
  period_end TEXT,
  report_date TEXT NOT NULL,
  timing TEXT NOT NULL CHECK (timing IN ('bmo','amc','dmh','unknown')),
  time_source TEXT NOT NULL,
  entry_session TEXT, reaction_session TEXT,
  entry_close REAL, reaction_open REAL, reaction_close REAL,
  missing_reason TEXT
);
CREATE INDEX past_reports_history ON past_reports(history_id);

-- Results and the estimates they were compared with, as Finnhub reports them.
CREATE TABLE quarter_results (
  id INTEGER PRIMARY KEY,
  history_id INTEGER NOT NULL REFERENCES histories(id),
  fiscal_year INTEGER NOT NULL,
  fiscal_quarter INTEGER NOT NULL,
  report_date TEXT, period_end TEXT,
  eps_actual REAL, eps_estimate REAL, revenue_actual REAL, revenue_estimate REAL
);
CREATE INDEX quarter_results_history ON quarter_results(history_id);

-- Revenue by quarter from SEC filings.
CREATE TABLE quarter_revenue (
  id INTEGER PRIMARY KEY,
  history_id INTEGER NOT NULL REFERENCES histories(id),
  period_end TEXT NOT NULL,
  value REAL NOT NULL,
  concept TEXT NOT NULL,
  derived INTEGER NOT NULL,
  filed TEXT NOT NULL
);
CREATE INDEX quarter_revenue_history ON quarter_revenue(history_id);

-- Month-end price and the trailing 12-month EPS that had been filed by then.
CREATE TABLE valuation_points (
  id INTEGER PRIMARY KEY,
  history_id INTEGER NOT NULL REFERENCES histories(id),
  session TEXT NOT NULL,
  price REAL NOT NULL,
  eps_ttm REAL,
  latest INTEGER NOT NULL
);
CREATE INDEX valuation_history ON valuation_points(history_id);

CREATE TABLE news_items (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  news_id TEXT NOT NULL,
  headline TEXT NOT NULL,
  publisher TEXT NOT NULL,
  url TEXT NOT NULL,
  published_at TEXT NOT NULL,
  fetch_id INTEGER NOT NULL REFERENCES fetches(id),
  UNIQUE (ticker, news_id)
);

-- Typed in by hand. A correction is a new entry; the old one stays.
CREATE TABLE guidance (
  id INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL,
  given_on TEXT NOT NULL,
  metric TEXT NOT NULL CHECK (metric IN ('eps','revenue')),
  period TEXT NOT NULL,
  low REAL NOT NULL,
  high REAL NOT NULL CHECK (high >= low),
  consensus REAL,
  fetch_id INTEGER NOT NULL REFERENCES fetches(id)
);
CREATE INDEX guidance_ticker ON guidance(ticker, given_on);
