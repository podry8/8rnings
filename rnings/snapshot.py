"""Daily snapshot: calendar and estimates, prices, then options. A source that
fails is recorded as failed; the rest carries on and nothing is filled in."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import asof, options
from .clock import (NEW_YORK, Sessions, is_session, previous_session, session_close, session_open, sessions_for,
                    to_db, utcnow)
from .config import Config
from .db import add_fetch, event_id, insert, transaction
from .fundamentals import SECTOR_FUNDS
from .sources import ALPACA_BARS, ALPACA_OPTIONS, ALPACA_QUOTE, FINNHUB, SourceError


def run(conn, cfg: Config, finnhub, alpaca, now=utcnow) -> dict:
    started = now()
    session = started.astimezone(NEW_YORK).date()
    if not is_session(session):
        return {"status": "skipped", "detail": "not a trading day"}
    errors: list[str] = []
    counts = {"reports": 0, "bars": 0, "quotes": 0, "options": 0}

    # 1. Calendar and estimates, a week at a time
    day, last = session, session + timedelta(days=cfg.calendar_days)
    while day <= last:
        end = min(day + timedelta(days=6), last)
        request = f"earnings calendar {day}..{end}"
        try:
            rows = finnhub.calendar(day, end)
        except SourceError as e:
            _failed(conn, FINNHUB, request, now(), e, errors)
        else:
            with transaction(conn):
                fetch = add_fetch(conn, FINNHUB, request, now())
                for r in rows:
                    insert(conn, "calendar_snapshots", event_id=event_id(conn, r.ticker, r.year, r.quarter),
                           fetch_id=fetch, report_date=r.report_date.isoformat(), timing=r.timing,
                           already_reported=int(r.already_reported), eps_estimate=r.eps_estimate,
                           revenue_estimate=r.revenue_estimate)
            counts["reports"] += len(rows)
        day = end + timedelta(days=1)

    # 2. Prices for the sector funds and for reports close enough to matter, the most urgent first
    near = near_reports(conn, cfg, session, now())
    tickers = SECTOR_FUNDS + list(dict.fromkeys(n.ticker for n in near))

    counts["bars"] = update_bars(conn, cfg, alpaca, tickers, session, now, errors)
    for i in range(0, len(tickers), 200):
        _quotes(conn, alpaca, tickers[i:i + 200], session, now, errors, counts)

    # 3. Options, only for stocks that pass the price and volume part of the filter
    for n in near:
        ticker, s = n.ticker, n.sessions
        if price_volume_problem(conn, cfg, ticker, now(), session):
            continue
        q = asof.quote(conn, ticker, now(), session)
        if q is None or q["price"] is None:
            continue  # no spot price: the option input stays missing
        request = f"option chain {ticker} from {s.reaction}"
        try:
            chain = alpaca.option_chain(ticker, s.reaction, q["price"])
        except SourceError as e:
            _failed(conn, ALPACA_OPTIONS, request, now(), e, errors)
            continue
        m = options.implied_move(chain, q["price"], s.reaction, session_open(session))
        with transaction(conn):
            insert(conn, "option_snapshots", event_id=n.event_id, reaction_session=s.reaction.isoformat(),
                   fetch_id=add_fetch(conn, ALPACA_OPTIONS, request, now()), has_options=int(m.has_options),
                   spot=q["price"], expiry=m.expiry and m.expiry.isoformat(), strike=m.strike,
                   call_bid=m.call and m.call.bid, call_ask=m.call and m.call.ask,
                   put_bid=m.put and m.put.bid, put_ask=m.put and m.put.ask,
                   implied_move=m.value, missing_reason=m.missing_reason)
        counts["options"] += 1

    status = "ok" if not errors else "failed" if not any(counts.values()) else "partial"
    detail = ", ".join(f"{k}: {v}" for k, v in counts.items())
    if errors:
        detail += f"; {len(errors)} failed, first: {errors[0]}"
    insert(conn, "job_runs", job="snapshot", session=session.isoformat(), started_at=to_db(started),
           finished_at=to_db(now()), status=status, detail=detail)
    return {"status": status, "detail": detail}


@dataclass(frozen=True)
class Near:
    entry: date
    ticker: str
    event_id: int
    sessions: Sessions


def near_reports(conn, cfg: Config, session: date, at: datetime) -> list[Near]:
    """Reports in the next days whose entry close is still ahead, soonest first."""
    horizon = (session + timedelta(days=cfg.options_days)).isoformat()
    out = []
    for row in asof.latest_calendar(conn, at):
        if not session.isoformat() <= row["report_date"] <= horizon or row["already_reported"]:
            continue
        s = sessions_for(date.fromisoformat(row["report_date"]), row["timing"])
        if s and session <= s.entry:
            out.append(Near(s.entry, row["ticker"], row["event_id"], s))
    return sorted(out, key=lambda n: (n.entry, n.ticker, n.event_id))


def price_volume_problem(conn, cfg: Config, ticker: str, at: datetime, session: date) -> str | None:
    """Why a stock fails the price and volume filter. Missing data is a failure, not a pass."""
    volume, last = asof.dollar_volume(conn, ticker, at, session, cfg.volume_sessions)
    if last is None:
        return "price_missing"
    if last["close"] <= cfg.min_price:
        return "price_too_low"
    if volume is None:
        return "volume_missing"
    if volume <= cfg.min_dollar_volume:
        return "volume_too_low"
    return None


def _failed(conn, source, request, at, error, errors):
    add_fetch(conn, source, request, at, str(error))
    errors.append(f"{source} {request[:60]}: {error}")


def update_bars(conn, cfg: Config, alpaca, tickers: list[str], session: date, now, errors: list[str]) -> int:
    counts = {"bars": 0}
    for i in range(0, len(tickers), 200):
        _bars(conn, cfg, alpaca, tickers[i:i + 200], session, now, errors, counts)
    return counts["bars"]


def _bars(conn, cfg, alpaca, tickers, session, now, errors, counts):
    # Stops at yesterday: today's bar is not finished yet.
    start, end = session - timedelta(days=cfg.price_days), previous_session(session)
    request = f"daily bars {start}..{end} for {len(tickers)} tickers from {tickers[0]}"
    try:
        found = alpaca.bars(tickers, start, end)
    except SourceError as e:
        if len(tickers) > 1 and str(e) == "HTTP 400":  # one bad ticker spoils the whole batch
            for half in (tickers[:len(tickers) // 2], tickers[len(tickers) // 2:]):
                _bars(conn, cfg, alpaca, half, session, now, errors, counts)
            return
        return _failed(conn, ALPACA_BARS, request, now(), e, errors)
    with transaction(conn):
        at = now()
        fetch = add_fetch(conn, ALPACA_BARS, request, at)
        known = {(t, r["session"]): tuple(r[k] for k in ("open", "high", "low", "close", "volume"))
                 for t in tickers for r in asof.bars(conn, t, at, cfg.price_days)}
        for b in found:
            values = (b.open, b.high, b.low, b.close, b.volume)
            if known.get((b.ticker, b.session.isoformat())) == values:
                continue  # unchanged; a split or correction is stored as a new version
            insert(conn, "daily_bars", ticker=b.ticker, session=b.session.isoformat(), fetch_id=fetch,
                   available_at=to_db(session_close(b.session)), open=b.open, high=b.high, low=b.low,
                   close=b.close, volume=b.volume)
            counts["bars"] += 1


def _quotes(conn, alpaca, tickers, session, now, errors, counts):
    request = f"last trade for {len(tickers)} tickers from {tickers[0]}"
    try:
        trades = alpaca.last_trades(tickers)
    except SourceError as e:
        if len(tickers) > 1 and str(e) == "HTTP 400":
            for half in (tickers[:len(tickers) // 2], tickers[len(tickers) // 2:]):
                _quotes(conn, alpaca, half, session, now, errors, counts)
            return
        return _failed(conn, ALPACA_QUOTE, request, now(), e, errors)
    with transaction(conn):
        fetch = add_fetch(conn, ALPACA_QUOTE, request, now())
        for t in tickers:
            price, at = trades.get(t, (None, None))
            reason = "no_trade" if price is None else "stale_trade" if at < session_open(session) else None
            insert(conn, "quote_snapshots", ticker=t, fetch_id=fetch, price=None if reason else price,
                   price_at=at and to_db(at), missing_reason=reason)
            counts["quotes"] += reason is None
