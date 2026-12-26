import sqlite3
from contextlib import contextmanager
from datetime import datetime
from importlib.resources import files
from pathlib import Path

from .clock import to_db

# Rows in these tables can be added but never changed or removed.
# Grouped by the migration that creates them.
APPEND_ONLY = {
    1: ["fetches", "earnings_events", "calendar_snapshots", "daily_bars", "quote_snapshots", "option_snapshots",
        "model_versions", "predictions", "prediction_skips", "outcomes", "job_runs"],
    2: ["histories", "past_reports", "quarter_results", "quarter_revenue", "valuation_points", "news_items", "guidance"],
    3: ["finder_models", "finder_predictions", "finder_outcomes"],
}
# INSERT OR REPLACE deletes the old row without firing its delete trigger,
# so rows that must stay put also refuse a second insert under the same key.
KEYS = {
    "predictions": ["event_id", "reaction_session", "model_version_id"],
    "outcomes": ["event_id", "kind"],
    "model_versions": ["name"],
    "finder_predictions": ["ticker", "signal_session"],
    "finder_outcomes": ["prediction_id"],
}


def _lock_sql(migration: int) -> str:
    out = []
    for t in APPEND_ONLY.get(migration, []):
        for op in ("UPDATE", "DELETE"):
            out.append(f"CREATE TRIGGER {t}_no_{op.lower()} BEFORE {op} ON {t} "
                       f"BEGIN SELECT RAISE(ABORT, '{t} is locked: rows cannot be changed or deleted'); END;")
        dup = "id = NEW.id"
        if t in KEYS:
            dup += " OR (" + " AND ".join(f"{k} = NEW.{k}" for k in KEYS[t]) + ")"
        if t == "predictions":
            dup += " OR row_hash = NEW.row_hash"
        if t not in ("earnings_events", "prediction_skips", "job_runs"):
            out.append(f"CREATE TRIGGER {t}_no_replace BEFORE INSERT ON {t} "
                       f"WHEN EXISTS (SELECT 1 FROM {t} WHERE {dup}) "
                       f"BEGIN SELECT RAISE(ABORT, '{t} is locked: row already exists'); END;")
    return "\n".join(out)


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    for f in sorted(files("rnings").joinpath("migrations").iterdir(), key=lambda p: p.name):
        number = int(f.name.split("_")[0])
        if conn.execute("PRAGMA user_version").fetchone()[0] >= number:
            continue
        sql = f.read_text() + "\n" + _lock_sql(number)
        conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version = {number};\nCOMMIT;")


@contextmanager
def transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def insert(conn: sqlite3.Connection, table: str, **row) -> int:
    cols = ", ".join(row)
    marks = ", ".join("?" * len(row))
    return conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(row.values())).lastrowid


def add_fetch(conn, source: str, request: str, fetched_at: datetime, error: str | None = None) -> int:
    return insert(conn, "fetches", source=source, request=request, fetched_at=to_db(fetched_at), error=error)


def event_id(conn, ticker: str, year: int, quarter: int) -> int:
    key = (ticker, year, quarter)
    q = "SELECT id FROM earnings_events WHERE ticker=? AND fiscal_year=? AND fiscal_quarter=?"
    row = conn.execute(q, key).fetchone()
    return row["id"] if row else insert(conn, "earnings_events", ticker=ticker, fiscal_year=year, fiscal_quarter=quarter)
