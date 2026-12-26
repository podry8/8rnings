"""The only place that reads model inputs. Every query takes a moment and
returns what had been fetched by then, so later data cannot get through."""
import sqlite3
from datetime import date, datetime

from .clock import NEW_YORK, is_session, previous_session, session_on_or_after, session_open, to_db


def latest_calendar(conn: sqlite3.Connection, at: datetime) -> list[sqlite3.Row]:
    """The newest calendar row of each report, as known at that moment."""
    return conn.execute("""
        SELECT e.ticker, c.*, f.source, f.fetched_at, MAX(f.fetched_at)
        FROM calendar_snapshots c JOIN fetches f ON f.id = c.fetch_id JOIN earnings_events e ON e.id = c.event_id
        WHERE f.fetched_at <= ? GROUP BY c.event_id ORDER BY e.ticker""", [to_db(at)]).fetchall()


def bars(conn, ticker: str, at: datetime, limit: int) -> list[sqlite3.Row]:
    """Newest version of each daily bar, latest session first."""
    return conn.execute("""
        SELECT b.*, f.source, f.fetched_at, MAX(f.fetched_at)
        FROM daily_bars b JOIN fetches f ON f.id = b.fetch_id
        WHERE b.ticker = ? AND f.fetched_at <= ? AND b.available_at <= ?
        GROUP BY b.session ORDER BY b.session DESC LIMIT ?""", [ticker, to_db(at), to_db(at), limit]).fetchall()


def _latest(conn, table: str, column: str, key, at: datetime, session: date):
    """Newest row fetched during this session; an older day's row does not count as current."""
    return conn.execute(f"""
        SELECT t.*, f.source, f.fetched_at FROM {table} t JOIN fetches f ON f.id = t.fetch_id
        WHERE t.{column} = ? AND f.fetched_at <= ? AND f.fetched_at >= ?
        ORDER BY f.fetched_at DESC, t.id DESC LIMIT 1""",
        [key, to_db(at), to_db(session_open(session))]).fetchone()


def quote(conn, ticker, at, session):
    return _latest(conn, "quote_snapshots", "ticker", ticker, at, session)


def option(conn, event_id, at, session):
    return _latest(conn, "option_snapshots", "event_id", event_id, at, session)


def known_gaps(conn, at: datetime) -> tuple[int, int, str | None]:
    """(number of known opening gaps, how many were up, when the last one was fetched)"""
    r = conn.execute("""
        SELECT COUNT(*) n, COALESCE(SUM(o.move > 0), 0) up, MAX(f.fetched_at) last
        FROM outcomes o JOIN fetches f ON f.id = o.fetch_id
        WHERE o.kind = 'opening_gap' AND o.available_at <= ? AND f.fetched_at <= ?""", [to_db(at)] * 2).fetchone()
    return r["n"], r["up"], r["last"]


def dollar_volume(conn, ticker: str, at: datetime, sessions: int) -> tuple[float | None, sqlite3.Row | None]:
    """(average close x volume, yesterday's bar). The bar is None when yesterday is
    missing; the average is None when any of the last `sessions` days is missing."""
    day, wanted = at.astimezone(NEW_YORK).date(), []
    for _ in range(sessions):
        day = previous_session(day) if is_session(day) else previous_session(session_on_or_after(day))
        wanted.append(day.isoformat())
    rows = {r["session"]: r for r in bars(conn, ticker, at, sessions)}
    last = rows.get(wanted[0])
    if last is None or any(d not in rows for d in wanted):
        return None, last
    return sum(rows[d]["close"] * rows[d]["volume"] for d in wanted) / sessions, last
