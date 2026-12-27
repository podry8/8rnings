"""Today's list, the prediction log and its scoring."""
import json
from datetime import date

import numpy as np
import pandas as pd

from .. import asof
from ..clock import from_db, session_after, session_close, to_db, utcnow
from ..db import insert, transaction
from . import cache
from .fetch import BENCHMARK
from .model import HORIZON, confidence, predict
from .signals import NAMES, SIGNALS, scaled

LISTED = 10


def written(name: str, v: float) -> str:
    return f"{v * 100:+.1f} pts" if SIGNALS[name][1] == "points" else f"{v:+.1%}"


def next_report_date(main, ticker: str, at) -> str | None:
    row = asof.next_report(main, ticker.replace("-", "."), at)  # Finnhub writes BRK.B, SEC and Yahoo BRK-B
    return row["report_date"] if row else None


def _reason(name: str, value: float, rank: float) -> str:
    """One signal in words: its value and where that stands among today's stocks."""
    share = (rank + 0.5) * 100
    place = f"higher than {share:.0f}% of stocks" if share >= 50 else f"lower than {100 - share:.0f}% of stocks"
    return f"{SIGNALS[name][0]} {written(name, value)}, {place}."


def explain(row: pd.Series, x: np.ndarray, weights: np.ndarray, side: str, middle: pd.Series,
            next_report: str | None, entry: date, exit_: date, swing: float | None) -> dict:
    """Reasons for, the biggest risk, and what would prove the call wrong."""
    push = x * weights * (1 if side == "up" else -1)
    order = [n for n in np.argsort(-push) if push[n] > 0 and np.isfinite(row[NAMES[n]])]
    reasons = [_reason(NAMES[n], row[NAMES[n]], x[n]) for n in order[:3]]
    against = int(np.argmin(push))
    if next_report and entry.isoformat() <= next_report <= exit_.isoformat():
        risk = f"Reports earnings on {next_report}, inside the 20 days. One report can outweigh every signal here."
    elif push[against] < 0:
        risk = "Points the other way: " + _reason(NAMES[against], row[NAMES[against]], x[against])
    else:
        risk = "No signal points the other way; the risk is ordinary price swings."
    if swing is not None:
        risk += f" Typical 20-day move against SPY: ±{swing:.0%}."
    wrong = [f"{'Trails' if side == 'up' else 'Beats'} SPY from the close of {entry} to the close of {exit_}."]
    if order:
        name = NAMES[order[0]]
        way = "falls below" if x[order[0]] > 0 else "rises above"
        wrong.append(f"Earlier sign: {SIGNALS[name][0].lower()} {way} the middle of the market (now {written(name, middle[name])}).")
    return {"reasons": reasons, "risk": risk, "wrong": " ".join(wrong)}


def save_model(main, session: date, model: dict, backtest: dict) -> int:
    return insert(main, "finder_models", created_at=to_db(utcnow()), data_session=session.isoformat(),
                  model_json=json.dumps(model), backtest_json=json.dumps(backtest))


def newest_model(main):
    return main.execute("SELECT * FROM finder_models ORDER BY id DESC LIMIT 1").fetchone()


def log_today(main, market, now=utcnow) -> dict:
    """Score every stock in the universe and log it, once per session. The first log counts."""
    saved = newest_model(main)
    if saved is None:
        raise SystemExit("No tested model yet. Run: rnings finder backtest")
    model, i = json.loads(saved["model_json"]), len(market.sessions) - 1
    session = market.sessions[i].date()
    entry, exit_ = session_after(session, 1), session_after(session, 1 + HORIZON)
    moment = now()
    if moment >= session_close(entry):
        raise SystemExit(f"Prices end on {session}; a list from them would be late. Run: rnings finder update")
    df = market.at(i)
    X = scaled(df)
    weights = np.array([model["weights"][n] for n in NAMES]) * model["slope"]
    score, chance = predict(model, X)
    middle = df[NAMES].median()
    done = {r["ticker"] for r in main.execute("SELECT ticker FROM finder_predictions WHERE signal_session = ?",
                                              [session.isoformat()])}
    counts = {"signal": 0, "no_edge": 0, "not_enough_data": 0}
    with transaction(main):
        for n, row in df.iterrows():
            if row["ticker"] in done:
                continue
            c = confidence(float(chance[n]), model["levels"])
            next_date = next_report_date(main, row["ticker"], moment)
            details = {
                "name": market.info.at[row["ticker"], "name"], "market_cap": row["market_cap"], "turnover": row["turnover"],
                "score": float(score[n]), "next_report": next_date,
                "last_release": row["last_release"].isoformat() if row["last_release"] else None,
                "filed": row["filed"], "period_end": row["period_end"].isoformat() if row["period_end"] else None,
                "sector": market.sector[market._column[row["ticker"]]],
                "signals": {s: None if pd.isna(row[s]) else float(row[s]) for s in NAMES},
                "prices_fetched_at": market.fetched[row["ticker"]],
            } | explain(row, X[n], weights, c.side, middle, next_date, entry, exit_, market.swing(i, row["ticker"]))
            insert(main, "finder_predictions", model_id=saved["id"], ticker=row["ticker"],
                   signal_session=session.isoformat(), entry_session=entry.isoformat(), exit_session=exit_.isoformat(),
                   entry_close_at=to_db(session_close(entry)), logged_at=to_db(moment), chance=float(chance[n]),
                   side=c.side, status=c.status, hit_rate=c.hit_rate, cases=c.cases, case_days=c.days,
                   completeness=float(row["completeness"]), details_json=json.dumps(details))
            counts[c.status] += 1
    return {"session": session.isoformat(), "logged": sum(counts.values()), "already_logged": len(done)} | counts


def score_due(main, store, now=utcnow) -> dict:
    """Fill in what happened once the 20 trading days are over. Without a price on both days
    the outcome stays open; it is counted as missing, not as a win or a loss."""
    moment, scored, missing = now(), 0, 0
    spy = cache.prices(store, BENCHMARK)
    due = main.execute("""SELECT p.* FROM finder_predictions p LEFT JOIN finder_outcomes o ON o.prediction_id = p.id
        WHERE o.id IS NULL AND p.exit_session < ? ORDER BY p.ticker""", [moment.date().isoformat()]).fetchall()
    series, source = {}, {}
    with transaction(main):
        for p in due:
            t, days = p["ticker"], [pd.Timestamp(p["entry_session"]), pd.Timestamp(p["exit_session"])]
            if t not in series:
                series = {t: cache.prices(store, t)}  # sorted by ticker, so one at a time is enough
                source = store.execute("SELECT source, fetched_at FROM prices WHERE ticker = ?", [t]).fetchone()
            df = series[t]
            if df is None or spy is None or any(d not in df.index or d not in spy.index for d in days) \
                    or from_db(source["fetched_at"]) < session_close(days[1].date()):
                missing += 1
                continue
            stock, market = (x.at[days[1], "adj_close"] / x.at[days[0], "adj_close"] - 1 for x in (df, spy))
            insert(main, "finder_outcomes", prediction_id=p["id"], stock_return=float(stock), spy_return=float(market),
                   beat=int(stock > market), price_source=source["source"], price_fetched_at=source["fetched_at"],
                   scored_at=to_db(moment))
            scored += 1
    return {"scored": scored, "due_but_price_missing": missing}


# --- For the page ------------------------------------------------------------

def page(main, now=utcnow) -> dict:
    """Everything the page shows, straight from the log."""
    saved = newest_model(main)
    last = main.execute("SELECT MAX(signal_session) s FROM finder_predictions").fetchone()["s"]
    out = {"model": saved, "backtest": json.loads(saved["backtest_json"]) if saved else None, "session": last,
           "up": [], "down": [], "counts": {}, "late": False, "best": []}
    if last:
        rows = main.execute("SELECT * FROM finder_predictions WHERE signal_session = ?", [last]).fetchall()
        rows = [dict(r) | {"d": json.loads(r["details_json"]),
                           "percent": r["chance"] if r["side"] == "up" else 1 - r["chance"]} for r in rows]
        rows.sort(key=lambda r: (-r["percent"], r["ticker"]))
        for side in ("up", "down"):
            mine = [r for r in rows if r["side"] == side]
            out[side] = [r for r in mine if r["status"] == "signal"][:LISTED]
            for r in out[side]:  # a date collected after the list was logged is still worth showing
                r["d"]["next_report"] = r["d"]["next_report"] or next_report_date(main, r["ticker"], now())
            out["counts"][side] = {s: sum(r["status"] == s for r in mine) for s in ("signal", "no_edge", "not_enough_data")}
        first = rows[0]
        out |= {"total": len(rows), "logged_at": first["logged_at"], "entry": first["entry_session"],
                "exit": first["exit_session"], "late": to_db(now()) >= first["entry_close_at"],
                "with_report_date": sum(r["d"]["next_report"] is not None for r in rows),
                "range": (min(r["chance"] for r in rows), max(r["chance"] for r in rows))}
    out["record"] = [dict(r) for r in main.execute("""
        SELECT p.side, p.status, COUNT(*) cases, COUNT(DISTINCT p.signal_session) days,
               SUM(CASE p.side WHEN 'up' THEN o.beat ELSE 1 - o.beat END) hits,
               AVG(CASE p.side WHEN 'up' THEN p.chance ELSE 1 - p.chance END) promised
        FROM finder_outcomes o JOIN finder_predictions p ON p.id = o.prediction_id
        GROUP BY p.side, p.status ORDER BY p.status DESC, p.side DESC""")]
    out["waiting"] = main.execute("""SELECT COUNT(*) FROM finder_predictions p
        LEFT JOIN finder_outcomes o ON o.prediction_id = p.id WHERE o.id IS NULL""").fetchone()[0]
    out["overdue"] = main.execute("""SELECT COUNT(*) FROM finder_predictions p
        LEFT JOIN finder_outcomes o ON o.prediction_id = p.id WHERE o.id IS NULL AND p.exit_session < ?""",
        [now().date().isoformat()]).fetchone()[0]
    return out
