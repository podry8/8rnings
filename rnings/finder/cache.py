"""The finder's download cache. Everything in it can be fetched again, so it lives
apart from the main database, whose rows cannot. Each row carries source and time."""
import io
import json
import sqlite3
import zlib
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from ..clock import to_db, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
  cik INTEGER PRIMARY KEY, ticker TEXT, name TEXT, sic TEXT, exchange TEXT,
  releases_json TEXT NOT NULL,      -- acceptance times of earnings releases (8-K item 2.02)
  last_report_filed TEXT,           -- newest 10-Q/10-K filing date
  full_history INTEGER NOT NULL,    -- 1 when older filing pages were read too
  source TEXT NOT NULL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prices (  -- one compressed table per ticker: session, close, adj_close, volume, split
  ticker TEXT PRIMARY KEY, data BLOB, sessions INTEGER NOT NULL, first TEXT, last TEXT,
  error TEXT, source TEXT NOT NULL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS facts (   -- compressed JSON: {concept: [[start, end, value, filed], ...]}
  cik INTEGER PRIMARY KEY, data BLOB, error TEXT, source TEXT NOT NULL, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ciks (    -- companies with a balance sheet or share count in a period
  period TEXT NOT NULL, concept TEXT NOT NULL, ciks_json TEXT NOT NULL,
  source TEXT NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (period, concept)
);
"""
COLUMNS = ["close", "adj_close", "volume", "split"]


def connect(path: str) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    return conn


def put(conn, table: str, **row) -> None:
    row.setdefault("fetched_at", to_db(utcnow()))
    conn.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                 list(row.values()))


def fresh_after(hours: float, now: datetime | None = None) -> str:
    return to_db((now or utcnow()) - timedelta(hours=hours))


def pack_prices(df: pd.DataFrame) -> bytes:
    buffer = io.BytesIO()
    np.savez(buffer, days=df.index.values.astype("datetime64[D]").astype("int32"),
             **{c: df[c].to_numpy("float64") for c in COLUMNS})
    return zlib.compress(buffer.getvalue(), 6)


def unpack_prices(blob: bytes) -> pd.DataFrame:
    with np.load(io.BytesIO(zlib.decompress(blob)), allow_pickle=False) as z:
        return pd.DataFrame({c: z[c] for c in COLUMNS}, index=pd.DatetimeIndex(z["days"].astype("datetime64[D]")))


def pack_json(x) -> bytes:
    return zlib.compress(json.dumps(x, separators=(",", ":")).encode(), 6)


def unpack_json(blob: bytes):
    return json.loads(zlib.decompress(blob))


def prices(conn, ticker: str) -> pd.DataFrame | None:
    row = conn.execute("SELECT data FROM prices WHERE ticker = ?", [ticker]).fetchone()
    return unpack_prices(row["data"]) if row and row["data"] else None
