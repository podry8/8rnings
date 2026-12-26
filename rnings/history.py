"""Looks up a company's past before its next report: past reports with their
price moves, results, revenue, valuation and news."""
from bisect import bisect_right
from datetime import date, timedelta

from . import asof
from .clock import NEW_YORK, UTC, from_db, is_session, previous_session, sessions_for, to_db, utcnow
from .config import Config
from .db import add_fetch, insert, transaction
from .fundamentals import quarterly_revenue, releases, sector_fund, timing_of, trailing_eps
from .snapshot import near_reports, price_volume_problem, update_bars
from .sources import ALPACA_BARS, ALPACA_NEWS, EPS_CONCEPT, FINNHUB, SEC, SourceError

PAST_REPORTS = 8
VALUATION_MONTHS = 24


def run(conn, cfg: Config, finnhub, alpaca, sec, now=utcnow, only: str | None = None) -> dict:
    """Refresh every stock that reports soon and passes the price and volume filter, or just one."""
    started = now()
    session = started.astimezone(NEW_YORK).date()
    errors = []
    if only:
        tickers = [only]
    elif not is_session(session):
        return {"status": "skipped", "detail": "not a trading day"}
    else:
        # Yesterday's close is new since the last snapshot, and the filter needs it.
        near = list(dict.fromkeys(n.ticker for n in near_reports(conn, cfg, session, started)))
        update_bars(conn, cfg, alpaca, near, session, now, errors)
        tickers = [t for t in near if not price_volume_problem(conn, cfg, t, now(), session)]
    done = failed = 0
    for ticker in tickers:
        latest = asof.history(conn, ticker, now())
        fresh = latest and not latest["problems"] and \
            latest["fetched_at"] >= to_db(now() - timedelta(days=cfg.history_max_age_days))
        if only or not fresh:
            problems = collect(conn, ticker, finnhub, alpaca, sec, now)
            done += 1
            failed += bool(problems)
            errors += problems
        errors += collect_news(conn, ticker, alpaca, now)
    status = "ok" if not errors else "partial" if done > failed else "failed"
    detail = f"companies: {done} of {len(tickers)} refreshed"
    if errors:
        detail += f"; {len(errors)} problems, first: {errors[0]}"
    insert(conn, "job_runs", job="history" if not only else f"history {only}", session=session.isoformat(),
           started_at=to_db(started), finished_at=to_db(now()), status=status, detail=detail)
    return {"status": status, "detail": detail}


def collect(conn, ticker: str, finnhub, alpaca, sec, now) -> list[str]:
    today = now().astimezone(NEW_YORK).date()
    since = today - timedelta(days=365 * 2 + 200)
    problems = []

    def attempt(name, call, default):
        try:
            return call()
        except SourceError as e:
            problems.append(f"{ticker} {name}: {e}")
            return default

    results = attempt("results (finnhub)", lambda: finnhub.past_results(ticker, since, today - timedelta(days=1)), [])
    cik = attempt("company number (sec)", lambda: sec.cik(ticker), None)
    sic, filings, facts = None, [], {}
    if cik:
        sic, filings = attempt("filings (sec)", lambda: sec.filings(cik, since), (None, []))
        facts = attempt("figures (sec)", lambda: sec.facts(cik), {})
    # Two years of valuation needs per-share figures filed up to a year and a half earlier.
    first, last = today - timedelta(days=365 * 4), previous_session(today) if is_session(today) else _last_session(today)
    adjusted = {b.session: b for b in attempt("prices (alpaca)", lambda: alpaca.bars([ticker], first, last), [])}
    raw = {b.session: b.close for b in
           attempt("unadjusted prices (alpaca)", lambda: alpaca.bars([ticker], first, last, "raw"), [])}

    reports = _past_reports(filings, results, adjusted, today)
    points = _valuation(facts.get(EPS_CONCEPT, []), adjusted, raw, today)
    with transaction(conn):
        source = "+".join([SEC, FINNHUB, ALPACA_BARS])
        history = insert(conn, "histories", ticker=ticker, sic=sic, sector_etf=sector_fund(sic),
                         fetch_id=add_fetch(conn, source, f"history of {ticker}", now(), "; ".join(problems) or None),
                         problems="; ".join(problems))
        for r in reports:
            insert(conn, "past_reports", history_id=history, **r)
        for q in results:
            insert(conn, "quarter_results", history_id=history, fiscal_year=q.year, fiscal_quarter=q.quarter,
                   report_date=q.report_date and q.report_date.isoformat(),
                   period_end=q.period_end and q.period_end.isoformat(), eps_actual=q.eps_actual,
                   eps_estimate=q.eps_estimate, revenue_actual=q.revenue_actual, revenue_estimate=q.revenue_estimate)
        for q in quarterly_revenue(facts)[-12:]:
            insert(conn, "quarter_revenue", history_id=history, period_end=q.period_end.isoformat(), value=q.value,
                   concept=q.concept, derived=int(q.derived), filed=q.filed.isoformat())
        for p in points:
            insert(conn, "valuation_points", history_id=history, **p)
    return problems


def _last_session(day: date) -> date:
    while not is_session(day):
        day -= timedelta(days=1)
    return day


def _past_reports(filings, results, bars, today) -> list[dict]:
    dated = [q for q in results if q.report_date]
    found = []
    for r in releases(filings, [q.report_date for q in dated]):
        day, timing = timing_of(r.accepted)
        other = next((q for q in dated if abs((q.report_date - day).days) <= 4 and q.timing in ("bmo", "amc")), None)
        source, problem = SEC, None
        if timing == "dmh" and other:
            # The filing often follows the press release by a few hours.
            day, timing, source = other.report_date, other.timing, FINNHUB
        elif other and sessions_for(day, timing) != sessions_for(other.report_date, other.timing):
            problem = "sources_disagree_on_report_time"
        found.append((r.period_end, day, timing, source, problem))
    # Companies without these SEC filings, such as many foreign ones
    for q in dated:
        if all(abs((q.report_date - day).days) > 30 for _, day, *_ in found):
            found.append((q.period_end, q.report_date, q.timing, FINNHUB, None))

    out = []
    for period_end, day, timing, source, problem in sorted(found, key=lambda x: x[1], reverse=True):
        s = sessions_for(day, timing)
        if s and s.reaction >= today:
            continue  # its reaction is not finished
        if s is None:
            problem = "report_time_unknown" if timing == "unknown" else "reported_during_trading"
        entry, reaction = (bars.get(s.entry), bars.get(s.reaction)) if s else (None, None)
        if not problem and not (entry and reaction):
            problem = "price_missing"
        ok = not problem
        out.append(dict(
            period_end=period_end and period_end.isoformat(), report_date=day.isoformat(), timing=timing,
            time_source=source, entry_session=s and s.entry.isoformat(), reaction_session=s and s.reaction.isoformat(),
            entry_close=entry.close if ok else None, reaction_open=reaction.open if ok else None,
            reaction_close=reaction.close if ok else None, missing_reason=problem))
        if len(out) == PAST_REPORTS:
            break
    return out


def _valuation(eps_facts, bars, raw, today) -> list[dict]:
    sessions = sorted(bars)
    if not sessions:
        return []

    def split_factor(filed: date):
        i = bisect_right(sessions, filed)
        day = sessions[i - 1] if i else None
        return bars[day].close / raw[day] if day and raw.get(day) else None

    ends = {}
    for d in sessions:
        ends[d.year, d.month] = d
    chosen = [d for d in ends.values() if d != sessions[-1]][-VALUATION_MONTHS:]
    out = [dict(session=d.isoformat(), price=bars[d].close, eps_ttm=trailing_eps(eps_facts, d, split_factor), latest=0)
           for d in chosen]
    last = sessions[-1]
    out.append(dict(session=last.isoformat(), price=bars[last].close,
                    eps_ttm=trailing_eps(eps_facts, today, split_factor), latest=1))
    return out


def collect_news(conn, ticker: str, alpaca, now) -> list[str]:
    last = conn.execute("SELECT MAX(published_at) FROM news_items WHERE ticker = ?", [ticker]).fetchone()[0]
    start = from_db(last) if last else now() - timedelta(days=100)
    try:
        items = alpaca.news(ticker, start.astimezone(UTC))
    except SourceError as e:
        add_fetch(conn, ALPACA_NEWS, f"news {ticker}", now(), str(e))
        return [f"{ticker} news: {e}"]
    with transaction(conn):
        fetch = add_fetch(conn, ALPACA_NEWS, f"news {ticker}", now())
        for n in items:
            if not conn.execute("SELECT 1 FROM news_items WHERE ticker=? AND news_id=?", [ticker, n.id]).fetchone():
                insert(conn, "news_items", ticker=ticker, news_id=n.id, headline=n.headline, publisher=n.publisher,
                       url=n.url, published_at=to_db(n.at), fetch_id=fetch)
    return []
