"""Finnhub and Alpaca clients. They only fetch and parse; nothing here fills
gaps. An absent value comes back as None. Keys go in headers, never in URLs."""
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import httpx

from .clock import UTC

FINNHUB = "finnhub"
ALPACA_BARS = "alpaca:sip:split-adjusted"
ALPACA_QUOTE = "alpaca:delayed_sip"
ALPACA_OPTIONS = "alpaca:indicative"
ALPACA_NEWS = "alpaca:news"
SEC = "sec"
MANUAL = "manual"


class SourceError(Exception):
    pass


class Http:
    def __init__(self, base: str, headers: dict, per_minute: int, transport=None, sleep=time.sleep):
        self.client = httpx.Client(base_url=base, headers=headers, timeout=20, transport=transport)
        self.gap = 60 / per_minute
        self.sleep = sleep
        self.last = 0.0

    def get(self, path: str, params: dict) -> dict:
        for attempt in range(3):
            wait = self.last + self.gap - time.monotonic()
            if wait > 0:
                self.sleep(wait)
            self.last = time.monotonic()
            try:
                r = self.client.get(path, params=params)
            except httpx.HTTPError as e:
                problem = type(e).__name__
            else:
                if r.status_code == 200:
                    try:
                        return r.json()
                    except ValueError:
                        raise SourceError("reply was not JSON") from None
                problem = f"HTTP {r.status_code}"
                if r.status_code != 429 and r.status_code < 500:
                    break
            if attempt < 2:
                self.sleep(2 ** attempt * 2)
        raise SourceError(problem)


def _num(x) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _time(s: str) -> datetime:
    # Alpaca sends nanoseconds; Python keeps microseconds.
    return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", s).replace("Z", "+00:00")).astimezone(UTC)


@dataclass(frozen=True)
class CalendarRow:
    ticker: str
    year: int
    quarter: int
    report_date: date
    timing: str
    eps_estimate: float | None
    revenue_estimate: float | None
    already_reported: bool


@dataclass(frozen=True)
class QuarterResult:
    year: int
    quarter: int
    report_date: date | None
    timing: str
    period_end: date | None
    eps_actual: float | None
    eps_estimate: float | None
    revenue_actual: float | None = None
    revenue_estimate: float | None = None


class Finnhub:
    CAP = 1500  # a reply this long may have been cut off

    def __init__(self, key: str, transport=None, sleep=time.sleep):
        self.http = Http("https://finnhub.io/api/v1", {"X-Finnhub-Token": key}, 50, transport, sleep)

    def calendar(self, start: date, end: date) -> list[CalendarRow]:
        data = self.http.get("/calendar/earnings", {"from": start.isoformat(), "to": end.isoformat()})
        raw = data.get("earningsCalendar")
        if raw is None:
            raise SourceError("reply has no earningsCalendar")
        if len(raw) >= self.CAP:
            if start == end:
                raise SourceError(f"{start} has {len(raw)} rows and may be cut off")
            mid = start + (end - start) // 2
            return self.calendar(start, mid) + self.calendar(mid + timedelta(days=1), end)
        rows = []
        for r in raw:
            if not (r.get("symbol") and r.get("date") and r.get("year") and r.get("quarter")):
                continue
            hour = r.get("hour") or ""
            rows.append(CalendarRow(
                r["symbol"], int(r["year"]), int(r["quarter"]), date.fromisoformat(r["date"]),
                hour if hour in ("bmo", "amc", "dmh") else "unknown",
                _num(r.get("epsEstimate")), _num(r.get("revenueEstimate")),
                _num(r.get("epsActual")) is not None or _num(r.get("revenueActual")) is not None))
        return rows


    def past_results(self, ticker: str, start: date, end: date) -> list[QuarterResult]:
        """Past quarters from the calendar, plus any quarter only the surprises list has."""
        out = {}
        data = self.http.get("/stock/earnings", {"symbol": ticker})
        for r in data if isinstance(data, list) else []:
            if r.get("year") and r.get("quarter") and _num(r.get("actual")) is not None:
                out[r["year"], r["quarter"]] = QuarterResult(
                    int(r["year"]), int(r["quarter"]), None, "unknown",
                    date.fromisoformat(r["period"]) if r.get("period") else None,
                    _num(r.get("actual")), _num(r.get("estimate")))
        data = self.http.get("/calendar/earnings", {"symbol": ticker, "from": start.isoformat(), "to": end.isoformat()})
        for r in data.get("earningsCalendar") or []:
            if not (r.get("date") and r.get("year") and r.get("quarter")) or _num(r.get("epsActual")) is None:
                continue
            key = r["year"], r["quarter"]
            hour = r.get("hour") or ""
            out[key] = QuarterResult(
                int(r["year"]), int(r["quarter"]), date.fromisoformat(r["date"]),
                hour if hour in ("bmo", "amc", "dmh") else "unknown", out[key].period_end if key in out else None,
                _num(r.get("epsActual")), _num(r.get("epsEstimate")), _num(r.get("revenueActual")),
                _num(r.get("revenueEstimate")))
        return sorted(out.values(), key=lambda q: (q.year, q.quarter))


@dataclass(frozen=True)
class Bar:
    ticker: str
    session: date
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class OptionQuote:
    expiry: date
    kind: str  # C or P
    strike: float
    bid: float | None
    ask: float | None
    at: datetime | None


OCC = re.compile(r"^[A-Z0-9.]+?(\d{6})([CP])(\d{8})$")


class Alpaca:
    def __init__(self, key_id: str, secret: str, transport=None, sleep=time.sleep):
        headers = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret}
        self.http = Http("https://data.alpaca.markets", headers, 180, transport, sleep)

    def _pages(self, path: str, params: dict):
        token = None
        while True:
            data = self.http.get(path, params | ({"page_token": token} if token else {}))
            yield data
            token = data.get("next_page_token")
            if not token:
                return

    def bars(self, tickers: list[str], start: date, end: date, adjustment: str = "split") -> list[Bar]:
        out = []
        params = {"symbols": ",".join(tickers), "timeframe": "1Day", "start": start.isoformat(),
                  "end": end.isoformat(), "adjustment": adjustment, "feed": "sip", "limit": 10000}
        for page in self._pages("/v2/stocks/bars", params):
            for ticker, bars in (page.get("bars") or {}).items():
                # Daily bars are stamped midnight New York, so the UTC date is the session.
                out += [Bar(ticker, _time(b["t"]).date(), b["o"], b["h"], b["l"], b["c"], b["v"]) for b in bars]
        return out

    def last_trades(self, tickers: list[str]) -> dict[str, tuple[float, datetime]]:
        data = self.http.get("/v2/stocks/trades/latest", {"symbols": ",".join(tickers), "feed": "delayed_sip"})
        return {t: (float(x["p"]), _time(x["t"])) for t, x in (data.get("trades") or {}).items()}

    def option_chain(self, ticker: str, first_expiry: date, spot: float) -> list[OptionQuote]:
        params = {"feed": "indicative", "limit": 1000, "expiration_date_gte": first_expiry.isoformat(),
                  "expiration_date_lte": (first_expiry + timedelta(days=45)).isoformat(),
                  "strike_price_gte": round(spot * 0.85, 2), "strike_price_lte": round(spot * 1.15, 2)}
        out = []
        for page in self._pages(f"/v1beta1/options/snapshots/{ticker}", params):
            for symbol, snap in (page.get("snapshots") or {}).items():
                m = OCC.match(symbol)
                if not m:
                    continue
                q = snap.get("latestQuote") or {}
                out.append(OptionQuote(datetime.strptime(m[1], "%y%m%d").date(), m[2], int(m[3]) / 1000,
                                       _num(q.get("bp")), _num(q.get("ap")), _time(q["t"]) if q.get("t") else None))
        return out



    def news(self, ticker: str, start: datetime) -> list["News"]:
        """The newest 50 headlines since `start`."""
        data = self.http.get("/v1beta1/news", {"symbols": ticker, "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                               "limit": 50, "sort": "desc", "include_content": "false"})
        return [News(str(n["id"]), n["headline"], n.get("source") or "", n.get("url") or "", _time(n["created_at"]))
                for n in data.get("news") or []]


@dataclass(frozen=True)
class News:
    id: str
    headline: str
    publisher: str
    url: str
    at: datetime


@dataclass(frozen=True)
class Filing:
    form: str
    period_end: date | None
    accepted: datetime
    items: str


class Sec:
    MAX_PAGES = 40  # large banks file thousands of notes, so two years can span many pages

    def __init__(self, contact: str = "", transport=None, sleep=time.sleep):
        agent = f"8rnings/0.2 {contact}".strip()
        self.http = Http("https://data.sec.gov", {"User-Agent": agent}, 300, transport, sleep)
        self._ciks: dict[str, int] = {}

    def cik(self, ticker: str) -> int | None:
        if not self._ciks:
            data = self.http.get("https://www.sec.gov/files/company_tickers.json", {})
            self._ciks = {r["ticker"]: int(r["cik_str"]) for r in data.values()}
        return self._ciks.get(ticker.replace(".", "-"))

    def filings(self, cik: int, since: date) -> tuple[str | None, list[Filing]]:
        """(industry code, quarterly and annual reports and earnings releases since that day)"""
        data = self.http.get(f"/submissions/CIK{cik:010d}.json", {})
        out = self._filings(data["filings"]["recent"])
        older = [f for f in data["filings"]["files"] if f["filingTo"] >= since.isoformat()]
        for f in older[:self.MAX_PAGES]:
            out += self._filings(self.http.get(f"/submissions/{f['name']}", {}))
        return data.get("sic") or None, [f for f in out if f.accepted.date() >= since]

    @staticmethod
    def _filings(r: dict) -> list[Filing]:
        out = []
        for i, form in enumerate(r["form"]):
            if form in ("10-Q", "10-K") or form == "8-K" and "2.02" in r["items"][i].split(","):
                end = r["reportDate"][i]
                out.append(Filing(form, date.fromisoformat(end) if end else None, _time(r["acceptanceDateTime"][i]),
                                  r["items"][i]))
        return out

    def facts(self, cik: int) -> dict:
        """US-GAAP figures from all filings: {concept: [{start, end, val, filed, ...}]}"""
        data = self.http.get(f"/api/xbrl/companyfacts/CIK{cik:010d}.json", {})
        out = {}
        for concept in REVENUE_CONCEPTS + [EPS_CONCEPT]:
            units = data.get("facts", {}).get("us-gaap", {}).get(concept, {}).get("units", {})
            rows = units.get("USD/shares" if concept == EPS_CONCEPT else "USD")
            if rows:
                out[concept] = [r for r in rows if r.get("start")]
        return out


EPS_CONCEPT = "EarningsPerShareDiluted"
REVENUE_CONCEPTS = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "RevenuesNetOfInterestExpense",
                    "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"]
