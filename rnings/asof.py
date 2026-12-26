"""The only place that reads model inputs. Every query takes a moment and
returns what had been fetched by then, so later data cannot get through."""
import sqlite3
from datetime import date, datetime

from .clock import NEW_YORK, previous_session, session_on_or_after, session_open, to_db


def latest_calendar(conn: sqlite3.Connection, at: datetime, ticker: str | None = None) -> list[sqlite3.Row]:
    """The newest calendar row of each report, as known at that moment."""
    return conn.execute("""
        SELECT e.ticker, e.fiscal_year, e.fiscal_quarter, c.*, f.source, f.fetched_at, MAX(f.fetched_at)
        FROM calendar_snapshots c JOIN fetches f ON f.id = c.fetch_id JOIN earnings_events e ON e.id = c.event_id
        WHERE f.fetched_at <= ? AND (? IS NULL OR e.ticker = ?)
        GROUP BY c.event_id ORDER BY e.ticker""", [to_db(at), ticker, ticker]).fetchall()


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


def dollar_volume(conn, ticker: str, at: datetime, session: date, sessions: int) -> tuple[float | None, sqlite3.Row | None]:
    """(average close x volume, bar of the day before `session`). The bar is None when that
    day is missing; the average is None when any of the last `sessions` days is missing."""
    day, wanted = session, []
    for _ in range(sessions):
        day = previous_session(day)
        wanted.append(day.isoformat())
    rows = {r["session"]: r for r in bars(conn, ticker, at, sessions)}
    last = rows.get(wanted[0])
    if last is None or any(d not in rows for d in wanted):
        return None, last
    return sum(rows[d]["close"] * rows[d]["volume"] for d in wanted) / sessions, last


def next_report(conn, ticker: str, at: datetime) -> sqlite3.Row | None:
    """The stock's nearest report that has not come out, as known at that moment."""
    day = at.astimezone(NEW_YORK).date().isoformat()
    rows = [r for r in latest_calendar(conn, at, ticker) if r["report_date"] >= day and not r["already_reported"]]
    return min(rows, key=lambda r: r["report_date"], default=None)


def history(conn, ticker: str, at: datetime) -> sqlite3.Row | None:
    return conn.execute("""
        SELECT h.*, f.source, f.fetched_at FROM histories h JOIN fetches f ON f.id = h.fetch_id
        WHERE h.ticker = ? AND f.fetched_at <= ? ORDER BY f.fetched_at DESC, h.id DESC LIMIT 1""", [ticker, to_db(at)]).fetchone()


def history_rows(conn, history_id: int, table: str, order: str) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM {table} WHERE history_id = ? ORDER BY {order}", [history_id]).fetchall()


def estimate_track(conn, event_id: int, column: str, since: date, at: datetime) -> list[sqlite3.Row]:
    """Every saved value of one estimate since the last report, oldest first."""
    return conn.execute(f"""
        SELECT c.{column} value, f.source, f.fetched_at FROM calendar_snapshots c JOIN fetches f ON f.id = c.fetch_id
        WHERE c.event_id = ? AND c.{column} IS NOT NULL AND f.fetched_at <= ? AND f.fetched_at > ?
        ORDER BY f.fetched_at""", [event_id, to_db(at), to_db(session_open(session_on_or_after(since)))]).fetchall()


def implied_move_before(conn, ticker: str, reaction: str, at: datetime) -> sqlite3.Row | None:
    """The last implied move we saved before an earlier report."""
    return conn.execute("""
        SELECT o.*, f.source, f.fetched_at FROM option_snapshots o JOIN fetches f ON f.id = o.fetch_id
        JOIN earnings_events e ON e.id = o.event_id
        WHERE e.ticker = ? AND o.reaction_session = ? AND f.fetched_at <= ? ORDER BY f.fetched_at DESC LIMIT 1""",
        [ticker, reaction, to_db(at)]).fetchone()


def guidance(conn, ticker: str, at: datetime) -> list[sqlite3.Row]:
    """Newest first."""
    return conn.execute("""
        SELECT g.*, f.source, f.fetched_at FROM guidance g JOIN fetches f ON f.id = g.fetch_id
        WHERE g.ticker = ? AND f.fetched_at <= ? ORDER BY g.given_on DESC, g.id DESC""", [ticker, to_db(at)]).fetchall()


def news(conn, ticker: str, since: date, at: datetime, limit: int = 10) -> list[sqlite3.Row]:
    return conn.execute("""
        SELECT n.*, f.source, f.fetched_at FROM news_items n JOIN fetches f ON f.id = n.fetch_id
        WHERE n.ticker = ? AND n.published_at >= ? AND f.fetched_at <= ? AND n.published_at <= ?
        ORDER BY n.published_at DESC LIMIT ?""",
        [ticker, since.isoformat(), to_db(at), to_db(at), limit]).fetchall()
