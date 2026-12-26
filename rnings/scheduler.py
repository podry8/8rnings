"""Runs the daily jobs around the real New York close, so early closes and
daylight saving changes need no attention."""
import logging
import time
from datetime import timedelta

from . import history, predict, snapshot
from .clock import NEW_YORK, cutoff, is_session, session_close, utcnow

log = logging.getLogger("rnings")


def due(conn, cfg, now) -> list[str]:
    session = now.astimezone(NEW_YORK).date()
    if not is_session(session):
        return []
    close, lock_at = session_close(session), cutoff(session, cfg.cutoff_lead_min)
    done = {r["job"] for r in conn.execute("SELECT job FROM job_runs WHERE session = ?", [session.isoformat()])}
    jobs = []
    if close - timedelta(minutes=cfg.history_lead_min) <= now < close - timedelta(minutes=cfg.snapshot_lead_min) \
            and "history" not in done:
        jobs.append("history")
    if close - timedelta(minutes=cfg.snapshot_lead_min) <= now < lock_at and "snapshot" not in done:
        jobs.append("snapshot")
    # After the close the lock job still runs, to list what was missed.
    if now >= lock_at and "lock" not in done:
        jobs.append("lock")
    return jobs


def run_forever(conn, cfg, finnhub, alpaca, sec):
    while True:
        for job in due(conn, cfg, utcnow()):
            try:
                if job == "history":
                    result = history.run(conn, cfg, finnhub, alpaca, sec)
                elif job == "snapshot":
                    result = snapshot.run(conn, cfg, finnhub, alpaca)
                else:
                    result = predict.lock(conn, cfg)
                log.info("%s: %s", job, result)
            except Exception:
                log.exception("%s failed and will be tried again", job)
        time.sleep(20)
