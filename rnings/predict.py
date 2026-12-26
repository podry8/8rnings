"""Lock one prediction per report at the cutoff, for every stock that passes
the filter. Reports without a prediction are listed with the reason."""
import hashlib
import json
from datetime import date, datetime

from . import asof
from .clock import NEW_YORK, cutoff, is_session, session_close, session_open, sessions_for, to_db, utcnow
from .config import Config
from .db import insert, transaction
from .snapshot import price_volume_problem

MIN_RESULTS = 200
HASHED = ["event_id", "model_version_id", "report_date", "timing", "entry_session", "reaction_session", "cutoff_at",
          "entry_close_at", "locked_at", "probability", "missing_reason", "known_results", "experimental",
          "inputs_json", "prev_hash"]


def _input(row, column: str, available_at: str | None = None, value=None, reason: str | None = None) -> dict:
    if row is None:
        return {"value": None, "missing_reason": reason or "not_collected"}
    v = value if value is not None else row[column] if column in row.keys() else None
    out = {"value": v, "source": row["source"], "fetched_at": row["fetched_at"],
           "available_at": available_at or row["fetched_at"]}
    if v is None:
        own = row["missing_reason"] if "missing_reason" in row.keys() else None
        out["missing_reason"] = reason or own or "not_provided_by_source"
    return out


def build_inputs(conn, cfg: Config, calendar_row, at: datetime, session: date) -> dict:
    """Everything known at `at`, each value with its source and times."""
    ticker, event = calendar_row["ticker"], calendar_row["event_id"]
    volume, bar = asof.dollar_volume(conn, ticker, at, cfg.volume_sessions)
    bar_at = bar["available_at"] if bar else None
    return {
        "eps_estimate": _input(calendar_row, "eps_estimate"),
        "revenue_estimate": _input(calendar_row, "revenue_estimate"),
        "last_price": _input(asof.quote(conn, ticker, at, session), "price"),
        "previous_close": _input(bar, "close", bar_at),
        "average_dollar_volume": _input(bar, "", bar_at, volume, None if volume else "too_few_sessions"),
        "implied_move": _input(asof.option(conn, event, at, session), "implied_move"),
    }


def _hash(row: dict) -> str:
    return hashlib.sha256(json.dumps([row[k] for k in HASHED], separators=(",", ":")).encode()).hexdigest()


def lock(conn, cfg: Config, now=utcnow) -> dict:
    started = now()
    session = started.astimezone(NEW_YORK).date()
    if not is_session(session):
        return {"status": "skipped", "detail": "not a trading day"}
    at, close = cutoff(session, cfg.cutoff_lead_min), session_close(session)
    if started < at:
        return {"status": "skipped", "detail": "the cutoff has not been reached"}
    model = conn.execute("SELECT * FROM model_versions WHERE kind = 'up_share' ORDER BY id DESC LIMIT 1").fetchone()
    n, up, _ = asof.known_gaps(conn, at)
    probability = up / n if n else None
    locked, skipped = 0, 0

    for row in asof.latest_calendar(conn, at):
        report = date.fromisoformat(row["report_date"])
        s = sessions_for(report, row["timing"])
        if s is None:
            # Either timing could make today the entry day, so say why there is no prediction.
            if session not in {sessions_for(report, t).entry for t in ("bmo", "amc")}:
                continue
        elif s.entry != session:
            continue
        with transaction(conn):
            # Read the clock per record: the job may run past the close.
            moment = now()
            reason = _skip_reason(conn, cfg, row, s, at, close, moment, session)
            if reason:
                skipped += conn.execute(
                    "INSERT OR IGNORE INTO prediction_skips (event_id, entry_session, reason, recorded_at) "
                    "VALUES (?,?,?,?)", [row["event_id"], session.isoformat(), reason, to_db(moment)]).rowcount
                continue
            key = [row["event_id"], s.reaction.isoformat(), model["id"]]
            if conn.execute("SELECT 1 FROM predictions WHERE event_id=? AND reaction_session=? "
                            "AND model_version_id=?", key).fetchone():
                continue
            previous = conn.execute("SELECT row_hash FROM predictions ORDER BY id DESC LIMIT 1").fetchone()
            record = {
                "event_id": row["event_id"], "model_version_id": model["id"], "report_date": row["report_date"],
                "timing": row["timing"], "entry_session": session.isoformat(),
                "reaction_session": s.reaction.isoformat(), "cutoff_at": to_db(at), "entry_close_at": to_db(close),
                "locked_at": to_db(moment), "probability": probability,
                "missing_reason": None if n else "no_known_results_yet", "known_results": n,
                "experimental": int(n < MIN_RESULTS),
                "inputs_json": json.dumps(build_inputs(conn, cfg, row, at, session), sort_keys=True),
                "prev_hash": previous["row_hash"] if previous else "",
            }
            insert(conn, "predictions", **record, row_hash=_hash(record))
            locked += 1

    detail = f"locked: {locked}, no prediction: {skipped}"
    insert(conn, "job_runs", job="lock", session=session.isoformat(), started_at=to_db(started),
           finished_at=to_db(now()), status="ok", detail=detail)
    return {"status": "ok", "detail": detail, "locked": locked, "skipped": skipped}


def _skip_reason(conn, cfg, row, s, at, close, moment, session) -> str | None:
    if row["fetched_at"] < to_db(session_open(session)):
        return "calendar_not_updated_today"
    if row["already_reported"]:
        return "already_reported"
    if s is None:
        return "report_time_unknown" if row["timing"] == "unknown" else "reports_during_trading"
    problem = price_volume_problem(conn, cfg, row["ticker"], at)
    if problem:
        return problem
    option = asof.option(conn, row["event_id"], at, session)
    if option is None:
        return "options_missing"
    if not option["has_options"]:
        return "no_listed_options"
    if moment >= close:
        return "missed_the_close"
    return None


def verify(conn) -> list[int]:
    """Ids of predictions whose content no longer matches the hash chain."""
    bad, previous = [], ""
    for row in conn.execute("SELECT * FROM predictions ORDER BY id"):
        if row["prev_hash"] != previous or _hash(dict(row)) != row["row_hash"]:
            bad.append(row["id"])
        previous = row["row_hash"]
    return bad
