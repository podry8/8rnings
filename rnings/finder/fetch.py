"""Downloads for the finder. A failed download is stored as an error and the
value stays missing; nothing is filled in from elsewhere."""
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from importlib.metadata import version

import numpy as np
import pandas as pd

from ..clock import NEW_YORK, UTC, from_db, is_session, previous_session, session_close, session_on_or_after, to_db, utcnow
from ..db import add_fetch, event_id, insert, transaction
from ..fundamentals import SECTOR_FUNDS
from ..sources import FINNHUB, REVENUE_CONCEPTS, SourceError, _time
from . import cache

log = logging.getLogger("rnings")

START = date(2015, 1, 1)
BENCHMARK = "SPY"
EXCHANGES = {"Nasdaq", "NYSE", "NYSE American", "CBOE", "Cboe BZX"}
# Commodity and crypto trusts, asset-backed notes and shells file reports too but are not operating companies.
NOT_STOCKS = {"6221", "6189", "6770"}
SEC_SOURCE = "sec:data.sec.gov"

FLOWS = {
    "revenue": REVENUE_CONCEPTS,
    "operating_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "operating_cash": ["NetCashProvidedByUsedInOperatingActivities",
                       "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"],
    "diluted_shares": ["WeightedAverageNumberOfDilutedSharesOutstanding",
                       "WeightedAverageNumberOfShareOutstandingBasicAndDiluted"],
    "basic_shares": ["WeightedAverageNumberOfSharesOutstandingBasic"],
}
BALANCES = {
    "receivables": ["AccountsReceivableNetCurrent", "ReceivablesNetCurrent"],
    "inventory": ["InventoryNet"],
    "assets": ["Assets"],
    "shares": ["EntityCommonStockSharesOutstanding", "CommonStockSharesOutstanding"],
}
CONCEPTS = {c for names in (FLOWS | BALANCES).values() for c in names}


# --- Companies ---------------------------------------------------------------

def company_numbers(conn, sec, today: date) -> list[int]:
    """Every company with a balance sheet or a share count in the last five quarters."""
    year, quarter = today.year, (today.month - 1) // 3 + 1
    out: set[int] = set()
    for _ in range(5):
        year, quarter = (year, quarter - 1) if quarter > 1 else (year - 1, 4)
        for concept in ("dei/EntityCommonStockSharesOutstanding/shares", "us-gaap/Assets/USD"):
            out |= frame(conn, sec, concept, f"CY{year}Q{quarter}I", max_age_hours=24 * 7)
    return sorted(out)


def frame(conn, sec, concept: str, period: str, max_age_hours: float = 24 * 365) -> set[int]:
    row = conn.execute("SELECT * FROM ciks WHERE period = ? AND concept = ? AND fetched_at > ?",
                       [period, concept, cache.fresh_after(max_age_hours)]).fetchone()
    if row:
        return set(json.loads(row["ciks_json"]))
    try:
        data = sec.http.get(f"/api/xbrl/frames/{concept}/{period}.json", {})
    except SourceError as e:
        log.warning("%s %s: %s", concept, period, e)
        return set()
    found = {int(r["cik"]) for r in data["data"]}
    cache.put(conn, "ciks", period=period, concept=concept, ciks_json=json.dumps(sorted(found)), source=SEC_SOURCE)
    return found


def _read_filings(r: dict, releases: list[str], reports: list[str]) -> None:
    for i, form in enumerate(r["form"]):
        if form == "8-K" and "2.02" in r["items"][i].split(","):
            releases.append(to_db(_time(r["acceptanceDateTime"][i])))
        elif form in ("10-Q", "10-K", "10-Q/A", "10-K/A"):
            reports.append(r["filingDate"][i])


def company(conn, sec, cik: int, full: bool) -> None:
    """Ticker, industry and earnings release times. `full` also reads older filing pages."""
    d = sec.http.get(f"/submissions/CIK{cik:010d}.json", {})
    releases, reports = [], []
    _read_filings(d["filings"]["recent"], releases, reports)
    old = conn.execute("SELECT * FROM companies WHERE cik = ?", [cik]).fetchone()
    if full and old and old["full_history"]:
        releases += json.loads(old["releases_json"])  # older pages do not change
    elif full:
        pages = [f for f in d["filings"]["files"] if f["filingTo"] >= START.isoformat()]
        for f in pages[:sec.MAX_PAGES]:
            _read_filings(sec.http.get(f"/submissions/{f['name']}", {}), releases, reports)
    # The first listed ticker stands for the company; other share classes are not separate rows.
    listed = next(((t, x) for t, x in zip(d.get("tickers") or [], d.get("exchanges") or []) if x in EXCHANGES), None)
    cache.put(conn, "companies", cik=cik, ticker=listed and listed[0], name=d.get("name"), sic=d.get("sic") or None,
              exchange=listed and listed[1], releases_json=json.dumps(sorted(set(releases))),
              last_report_filed=max(reports, default=None), full_history=int(full), source=SEC_SOURCE)


def companies(conn, sec, ciks: list[int], full: bool, max_age_hours: float) -> list[str]:
    """Refresh the companies whose row is missing, old or without the older pages."""
    have = {r["cik"] for r in conn.execute("SELECT cik FROM companies WHERE fetched_at > ? AND full_history >= ?",
                                           [cache.fresh_after(max_age_hours), int(full)])}
    return _each(ciks, have, "companies", lambda cik: company(conn, sec, cik, full))


def _each(items, have, label, job) -> list[str]:
    errors, todo = [], [i for i in items if i not in have]
    for n, item in enumerate(todo, 1):
        try:
            job(item)
        except (SourceError, KeyError, ValueError) as e:
            errors.append(f"{label} {item}: {type(e).__name__} {e}")
        if n % 250 == 0 or n == len(todo):
            log.info("%s: %d of %d, %d failed", label, n, len(todo), len(errors))
    return errors


def listed(conn) -> pd.DataFrame:
    """Domestic filers (10-K/10-Q) on a US exchange, one row per ticker."""
    rows = conn.execute("""SELECT cik, ticker, name, sic, exchange, last_report_filed FROM companies
        WHERE ticker IS NOT NULL AND last_report_filed IS NOT NULL ORDER BY cik""").fetchall()
    df = pd.DataFrame([dict(r) for r in rows],
                      columns=["cik", "ticker", "name", "sic", "exchange", "last_report_filed"])
    # A dash and P marks a preferred share, a dash and UN a unit: neither is the company's stock.
    df = df[~df["ticker"].str.contains(r"-(?:P[A-Z]?|UN)$")]
    return df[~df["sic"].isin(NOT_STOCKS)].drop_duplicates("ticker").reset_index(drop=True)


# --- Fundamentals ------------------------------------------------------------

def company_facts(conn, sec, cik: int) -> None:
    data = sec.http.get(f"/api/xbrl/companyfacts/CIK{cik:010d}.json", {}).get("facts", {})
    out = {}
    for concept in CONCEPTS:
        units = (data.get("us-gaap", {}).get(concept) or data.get("dei", {}).get(concept) or {}).get("units", {})
        rows = units.get("shares") if "Shares" in concept or "ShareOut" in concept else units.get("USD")
        if rows:
            out[concept] = [[r.get("start"), r["end"], r["val"], r["filed"]] for r in rows]
    cache.put(conn, "facts", cik=cik, data=cache.pack_json(out), source=SEC_SOURCE)


def fundamentals(conn, sec, ciks: list[int]) -> list[str]:
    """Download again only when a newer quarterly or annual report has been filed."""
    have = set()
    for r in conn.execute("""SELECT f.cik, f.fetched_at, c.last_report_filed FROM facts f JOIN companies c USING (cik)"""):
        # A day's margin: the figures can appear a little after the filing.
        if r["fetched_at"][:10] > ((date.fromisoformat(r["last_report_filed"]) + timedelta(days=1)).isoformat()
                                   if r["last_report_filed"] else ""):
            have.add(r["cik"])
    return _each(ciks, have, "facts", lambda cik: company_facts(conn, sec, cik))


# --- Prices ------------------------------------------------------------------

def last_finished_session(now: datetime) -> date:
    """The newest session whose final prices should be out: one hour after the close."""
    day = session_on_or_after(now.astimezone(NEW_YORK).date())
    while not is_session(day) or now < session_close(day) + timedelta(hours=1):
        day = previous_session(day)
    return day


def _yfinance():
    """yfinance on query1, one of Yahoo's two equal API hosts. Prices need no cookie, so when
    Yahoo's cookie host cannot be reached the library is told to go on without one."""
    import httpx
    import yfinance as yf
    from yfinance import base, const, data
    from yfinance.scrapers import history

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    for module in (const, base, history):
        if hasattr(module, "_BASE_URL_"):
            module._BASE_URL_ = const._QUERY1_URL_
    try:
        httpx.get("https://fc.yahoo.com", timeout=10)
    except httpx.HTTPError:
        if hasattr(data.YfData, "_get_cookie_and_crumb"):
            data.YfData._get_cookie_and_crumb = lambda self, *a, **k: (None, None)
    return yf


def download(yf, ticker: str, end: date) -> pd.DataFrame:
    df = yf.Ticker(ticker).history(start=START.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                                   auto_adjust=False, actions=True, raise_errors=True, timeout=30)
    if df.empty:
        raise SourceError("no prices")
    df.index = pd.DatetimeIndex(df.index.tz_localize(None).normalize())
    out = pd.DataFrame({"close": df["Close"], "adj_close": df["Adj Close"], "volume": df["Volume"],
                        "split": df["Stock Splits"].replace(0, 1.0)}).dropna(subset=["close", "adj_close"])
    out = out[~out.index.duplicated(keep="last")]
    return out[(out["close"] > 0) & (out["adj_close"] > 0) & (out.index <= pd.Timestamp(end))]


def prices(conn, tickers: list[str], end: date, per_minute: int = 240, get=None) -> list[str]:
    """Whole series in one download each, so a split can never mix two scales."""
    finished = to_db(session_close(end) + timedelta(hours=1))
    have = {r["ticker"] for r in conn.execute("SELECT ticker FROM prices WHERE fetched_at >= ? AND error IS NULL", [finished])}
    todo = [t for t in dict.fromkeys(tickers) if t not in have]
    if not todo:
        return []
    get = get or (lambda ticker, yf=_yfinance(): download(yf, ticker, end))
    source, errors, limited = f"yahoo:yfinance-{version('yfinance')}", [], 0

    def one(ticker):
        for attempt in range(3):
            try:
                return ticker, get(ticker), None
            except Exception as e:  # yfinance raises many kinds
                problem = f"{type(e).__name__}: {e}"[:200]
                if "RateLimit" not in problem and attempt:
                    break
                time.sleep(20 * (attempt + 1) if "RateLimit" in problem else 1)
        return ticker, None, problem

    workers = 4
    with ThreadPoolExecutor(workers) as pool:
        for i in range(0, len(todo), 40):
            began = time.monotonic()
            for ticker, df, error in pool.map(one, todo[i:i + 40]):
                if error:
                    errors.append(f"prices {ticker}: {error}")
                    limited = limited + 1 if "RateLimit" in error else 0
                    # Keep an older good series rather than wiping it; its age stays visible.
                    if conn.execute("SELECT 1 FROM prices WHERE ticker = ? AND data IS NOT NULL", [ticker]).fetchone():
                        continue
                    cache.put(conn, "prices", ticker=ticker, sessions=0, error=error, source=source)
                else:
                    limited = 0
                    cache.put(conn, "prices", ticker=ticker, data=cache.pack_prices(df), sessions=len(df),
                              first=str(df.index[0].date()), last=str(df.index[-1].date()), source=source)
            if limited >= 20:
                errors.append("Yahoo is refusing requests: stopped early, run again later")
                break
            time.sleep(max(0, 40 * 60 / per_minute - (time.monotonic() - began)))
            if (i // 40) % 10 == 9:
                log.info("prices: %d of %d, %d failed", i + 40, len(todo), len(errors))
    return errors


def ever_liquid(conn, tickers: list[str], min_turnover: float) -> list[str]:
    """Stocks whose 20-day average turnover ever passed the limit, not only today's winners."""
    out = []
    for t in tickers:
        df = cache.prices(conn, t)
        if df is not None and len(df) >= 20:
            if np.nanmax((df["close"] * df["volume"]).rolling(20).mean().to_numpy()) > min_turnover:
                out.append(t)
    return out


# --- Earnings dates and estimates --------------------------------------------

def estimates(main, finnhub, today: date, days: int = 100) -> list[str]:
    """Log today's calendar and estimates in the main database, once a day."""
    done = main.execute("""SELECT 1 FROM calendar_snapshots c JOIN fetches f ON f.id = c.fetch_id
        WHERE f.fetched_at > ? LIMIT 1""", [cache.fresh_after(12)]).fetchone()
    errors, day = [], today
    while not done and day <= today + timedelta(days=days):
        end = day + timedelta(days=6)
        request = f"finder earnings calendar {day}..{end}"
        try:
            rows = finnhub.calendar(day, end)
        except SourceError as e:
            add_fetch(main, FINNHUB, request, utcnow(), str(e))
            errors.append(f"{request}: {e}")
        else:
            with transaction(main):
                fetch = add_fetch(main, FINNHUB, request, utcnow())
                for r in rows:
                    insert(main, "calendar_snapshots", event_id=event_id(main, r.ticker, r.year, r.quarter),
                           fetch_id=fetch, report_date=r.report_date.isoformat(), timing=r.timing,
                           already_reported=int(r.already_reported), eps_estimate=r.eps_estimate,
                           revenue_estimate=r.revenue_estimate)
        day = end + timedelta(days=1)
    return errors


# --- All of it ---------------------------------------------------------------

def update(conn, main, cfg, sec, finnhub, now: datetime | None = None) -> dict:
    now = now or utcnow()
    today, end = now.astimezone(NEW_YORK).date(), last_finished_session(now)
    errors = []
    numbers = company_numbers(conn, sec, today)
    errors += companies(conn, sec, numbers, full=False, max_age_hours=24 * 7)
    stocks = listed(conn)
    # Funds first: without SPY nothing else can be measured.
    errors += prices(conn, [BENCHMARK] + SECTOR_FUNDS, end)
    # A stock that was never liquid is looked at again once a month.
    known = {r["ticker"]: r for r in conn.execute("SELECT ticker, fetched_at FROM prices")}
    month = cache.fresh_after(24 * 30, now)
    liquid = set(ever_liquid(conn, [t for t in stocks["ticker"] if t in known], cfg.finder_min_turnover))
    errors += prices(conn, [t for t in stocks["ticker"] if t in liquid or t not in known or known[t]["fetched_at"] < month], end)
    liquid = set(ever_liquid(conn, list(stocks["ticker"]), cfg.finder_min_turnover))
    ciks = stocks.loc[stocks["ticker"].isin(liquid), "cik"].tolist()
    errors += companies(conn, sec, ciks, full=True, max_age_hours=20)
    errors += fundamentals(conn, sec, ciks)
    errors += estimates(main, finnhub, today) if finnhub else ["earnings dates and estimates: FINNHUB_API_KEY is not set"]
    return {"listed": len(stocks), "ever_liquid": len(liquid), "session": end.isoformat(), "errors": errors}
