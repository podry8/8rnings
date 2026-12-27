"""The signals. Every number uses only what was public on its day: prices up to that
close, and SEC figures from the day after their filing date, never the quarter end."""
import json
from bisect import bisect_right
from datetime import date, timedelta
from multiprocessing import Pool

import numpy as np
import pandas as pd

from ..clock import NEW_YORK, from_db
from ..fundamentals import SECTOR_FUNDS, sector_fund
from . import cache
from .fetch import BALANCES, BENCHMARK, FLOWS, listed

# name: (label, how the value is written)
SIGNALS = {
    "rs_spy": ("6-month return minus SPY", "points"),
    "rs_sector": ("3-month return minus its sector fund", "points"),
    "from_high": ("Distance from 52-week high", "pct"),
    "earnings_reaction": ("Move vs SPY on last earnings", "points"),
    "revenue_growth": ("Revenue growth, year on year", "pct"),
    "margin_trend": ("Operating margin change, year on year", "points"),
    "cash_vs_profit": ("Free cash flow minus net income, share of assets", "points"),
    "receivables_gap": ("Receivables growth minus sales growth", "points"),
    "inventory_gap": ("Inventory growth minus sales growth", "points"),
    "dilution": ("Change in diluted shares, year on year", "pct"),
}
NAMES = list(SIGNALS)
FILED = ["revenue_growth", "margin_trend", "cash_vs_profit", "receivables_gap", "inventory_gap", "dilution"]
STALE_DAYS = 200        # older quarters no longer describe the company
REACTION_SESSIONS = 80  # a little over one quarter


# --- SEC figures -------------------------------------------------------------

def _d(text: str) -> date:
    return date.fromisoformat(text)


class Known:
    """What one company had filed by some day. Later filings overwrite earlier figures."""

    def __init__(self, split_after):
        self.split_after = split_after  # filing date -> factor to today's share basis
        self.flows: dict[str, dict] = {}
        self.balances: dict[str, dict] = {}

    def add(self, concept, start, end, value, filed):
        if start:
            days = (_d(end) - _d(start)).days + 1
            self.flows.setdefault(concept, {}).setdefault(_d(end), {})[days] = (value, filed)
        else:
            self.balances.setdefault(concept, {})[_d(end)] = (value, filed)

    @staticmethod
    def near(table: dict, day: date, slack: int = 10):
        best = min(table, key=lambda d: abs((d - day).days), default=None)
        return best if best and abs((best - day).days) <= slack else None

    @staticmethod
    def pick(spans: dict, low: int, high: int):
        return next((v[0] for days, v in spans.items() if low <= days <= high), None)

    def quarter(self, concept: str, end: date) -> float | None:
        """One quarter: as filed, or year-to-date minus the previous year-to-date."""
        table = self.flows.get(concept, {})
        end = self.near(table, end)
        if end is None:
            return None
        spans = table[end]
        direct = self.pick(spans, 75, 105)
        if direct is not None:
            return direct
        before = self.near({d: 0 for d in table if d < end}, end - timedelta(days=91))
        for low, high, plow, phigh in ((350, 380, 255, 290), (255, 290, 165, 200), (165, 200, 75, 105)):
            total = self.pick(spans, low, high)
            if total is not None and before:
                part = self.pick(table[before], plow, phigh)
                return None if part is None else total - part
        return None

    def year(self, concept: str, end: date) -> float | None:
        """Last twelve months: the full year, or year + this year-to-date - last year-to-date."""
        table = self.flows.get(concept, {})
        end = self.near(table, end)
        if end is None:
            return None
        full = self.pick(table[end], 350, 380)
        if full is not None:
            return full
        spans = [d for d in table[end] if d < 300]
        if not spans:
            return None
        days = max(spans)
        last_year = self.near(table, end - timedelta(days=days))
        same = self.near(table, end - timedelta(days=364))
        if last_year is None or same is None:
            return None
        whole, part = self.pick(table[last_year], 350, 380), self.pick(table[same], days - 10, days + 10)
        return None if whole is None or part is None else whole + table[end][days][0] - part

    def balance(self, name: str, end: date) -> tuple[float, float] | None:
        """(value now, value a year earlier) from one line of the accounts."""
        for concept in BALANCES[name]:
            table = self.balances.get(concept, {})
            now, before = self.near(table, end), self.near(table, end - timedelta(days=364))
            if now and before:
                return table[now][0], table[before][0]
        return None

    def shares(self, today: date) -> float | None:
        """Shares outstanding on today's split basis; the quarter's average count when a company
        with several share classes reports no single total."""
        for concept in BALANCES["shares"]:
            table = self.balances.get(concept, {})
            if table and (today - max(table)).days <= STALE_DAYS and table[max(table)][0] > 0:
                value, filed = table[max(table)]
                return value * self.split_after(filed)
        for concept in FLOWS["diluted_shares"] + FLOWS["basic_shares"]:
            table = self.flows.get(concept, {})
            if table and (today - max(table)).days <= STALE_DAYS:
                value, filed = table[max(table)][min(table[max(table)])]
                if value > 0:
                    return value * self.split_after(filed)
        return None

    def dilution(self) -> tuple[date, float] | None:
        for concept in FLOWS["diluted_shares"]:
            table = self.flows.get(concept, {})
            if not table:
                continue
            end = max(table)
            before = self.near(table, end - timedelta(days=364))
            if before is None:
                continue
            for low, high in ((75, 105), (350, 380)):
                pair = [next((v[0] * self.split_after(v[1]) for d, v in table[e].items() if low <= d <= high), None)
                        for e in (end, before)]
                # A 20-fold change is a filing in thousands next to one in units, not real dilution.
                if None not in pair and min(pair) > 0 and max(pair) / min(pair) < 20:
                    return end, pair[0] / pair[1] - 1
        return None

    def signals(self, today: date) -> dict:
        out = {"shares": self.shares(today), "period_end": None} | dict.fromkeys(FILED)
        found = self.dilution()
        if found and (today - found[0]).days <= STALE_DAYS:
            out["dilution"] = found[1]
        # Sales: the line with the newest quarter, in the project's order of preference.
        best = None
        for concept in FLOWS["revenue"]:
            table = self.flows.get(concept, {})
            for end in sorted(table, reverse=True)[:2]:
                now, before = self.quarter(concept, end), self.quarter(concept, end - timedelta(days=364))
                if now is not None and before is not None and before > 0:
                    if best is None or end > best[0]:
                        best = end, now, before
                    break
        if best is None or (today - best[0]).days > STALE_DAYS:
            return out
        end, sales, sales_before = best
        growth = sales / sales_before - 1
        out |= {"period_end": end, "revenue_growth": growth}
        for name in ("operating_income", "net_income"):
            pairs = [(self.quarter(c, end), self.quarter(c, end - timedelta(days=364))) for c in FLOWS[name]]
            pair = next((p for p in pairs if None not in p), None)
            if pair and sales > 0:
                out["margin_trend"] = pair[0] / sales - pair[1] / sales_before
                break
        cash, capex, profit = (next((v for c in FLOWS[n] if (v := self.year(c, end)) is not None), None)
                               for n in ("operating_cash", "capex", "net_income"))
        assets = self.balances.get("Assets", {})
        at = self.near(assets, end)
        if None not in (cash, capex, profit) and at and assets[at][0] > 0:
            out["cash_vs_profit"] = (cash - capex - profit) / assets[at][0]
        for name, signal in (("receivables", "receivables_gap"), ("inventory", "inventory_gap")):
            pair = self.balance(name, end)
            if pair and pair[1] > 0:
                out[signal] = pair[0] / pair[1] - 1 - growth
        return out


def filed_signals(facts: dict, splits: list[tuple[str, float]], since: str = "2014-06-01") -> list[dict]:
    """The filed signals after each filing day, oldest first: [{filed, period_end, shares, ...}]"""
    days = [d for d, _ in splits]
    after = [1.0]
    for _, ratio in reversed(splits):
        after.append(after[-1] * ratio)
    after.reverse()  # after[i] = product of the splits from number i on

    known = Known(lambda filed: after[bisect_right(days, filed)])
    rows = sorted(((filed, concept, start, end, value) for concept, items in facts.items()
                   for start, end, value, filed in items if value is not None and filed >= end), key=lambda r: r[0])
    out, i = [], 0
    while i < len(rows):
        filed = rows[i][0]
        while i < len(rows) and rows[i][0] == filed:
            _, concept, start, end, value = rows[i]
            known.add(concept, start, end, value, filed)
            i += 1
        if filed >= since:
            out.append({"filed": filed} | known.signals(_d(filed)))
    return out


def _job(args):
    cik, blob, splits = args
    return cik, filed_signals(cache.unpack_json(blob), splits)


# --- Prices and the panel ----------------------------------------------------

class Market:
    """Price tables (sessions x tickers) and every signal, looked up by session number."""

    def __init__(self, conn, cfg, processes: int = 4):
        spy = cache.prices(conn, BENCHMARK)
        if spy is None:
            raise SystemExit("No SPY prices yet. Run: rnings finder update")
        self.cfg, self.sessions = cfg, spy.index
        self.info = listed(conn).set_index("ticker")
        funds, close, adj, turnover, splits = {}, {}, {}, {}, {}
        for fund in SECTOR_FUNDS:
            df = cache.prices(conn, fund)
            if df is not None:
                funds[fund] = df["adj_close"].reindex(self.sessions).to_numpy()
        with_facts = {r["cik"] for r in conn.execute("SELECT cik FROM facts WHERE data IS NOT NULL")}
        fetched = {}
        for r in conn.execute("SELECT ticker, data, fetched_at FROM prices WHERE data IS NOT NULL"):
            t = r["ticker"]
            if t not in self.info.index or int(self.info.at[t, "cik"]) not in with_facts:
                continue
            df = cache.unpack_prices(r["data"])
            fetched[t] = r["fetched_at"]
            splits[t] = [(str(d.date()), s) for d, s in df["split"][df["split"] != 1].items() if s > 0]
            df = df.reindex(self.sessions)
            close[t], adj[t] = df["close"].to_numpy(), df["adj_close"].to_numpy()
            turnover[t] = (df["close"] * df["volume"]).rolling(20).mean().to_numpy()
        self.tickers, self.fetched = list(close), fetched
        shape = (len(self.sessions), 0)
        self.close, self.adj, self.turnover = (np.column_stack(list(x.values())) if x else np.empty(shape)
                                               for x in (close, adj, turnover))
        self.spy = spy["adj_close"].to_numpy()
        self.sector = [sector_fund(sic if isinstance(sic := self.info.at[t, "sic"], str) else None) for t in self.tickers]
        empty = np.full(len(self.sessions), np.nan)
        self.fund = np.column_stack([funds.get(s, empty) for s in self.sector]) if close else np.empty(shape)
        self.high = pd.DataFrame(self.adj).rolling(252, min_periods=252).max().to_numpy()
        self._releases(conn)
        self._filings(conn, splits, processes)

    def _releases(self, conn):
        """Reaction to each release: last close before it to the first close after it, minus SPY."""
        self.reactions = []
        days = self.sessions.values.astype("datetime64[D]")
        raw = {r["ticker"]: r["releases_json"] for r in conn.execute("SELECT ticker, releases_json FROM companies")}
        for col, t in enumerate(self.tickers):
            found = {}
            for text in json.loads(raw[t]):
                at = from_db(text).astimezone(NEW_YORK)
                after_close = at.hour >= 16
                i = int(np.searchsorted(days, np.datetime64(at.date()), side="right" if after_close else "left"))
                if 0 < i < len(days):
                    move = self.adj[i, col] / self.adj[i - 1, col] - self.spy[i] / self.spy[i - 1]
                    if np.isfinite(move):
                        found[i] = move
            keys = sorted(found)
            self.reactions.append((keys, [found[k] for k in keys]))

    def _filings(self, conn, splits, processes):
        jobs = []
        for t in self.tickers:
            cik = int(self.info.at[t, "cik"])
            jobs.append((cik, conn.execute("SELECT data FROM facts WHERE cik = ?", [cik]).fetchone()["data"], splits[t]))
        if processes > 1 and len(jobs) > 50:
            with Pool(processes) as pool:
                done = dict(pool.imap_unordered(_job, jobs, chunksize=20))
        else:
            done = dict(map(_job, jobs))
        self.filings = [done[int(self.info.at[t, "cik"])] for t in self.tickers]
        self.filed_days = [[f["filed"] for f in rows] for rows in self.filings]

    def at(self, i: int) -> pd.DataFrame:
        """All signals after the close of session i, for the stocks inside the universe that day."""
        if i < 252:
            raise ValueError("needs a year of prices first")
        today = self.sessions[i].date()
        liquid = np.flatnonzero((self.turnover[i] > self.cfg.finder_min_turnover) & np.isfinite(self.adj[i]))
        rows = []
        for col in liquid:
            n = bisect_right(self.filed_days[col], (today - timedelta(days=1)).isoformat())  # public since yesterday
            filing = self.filings[col][n - 1] if n else None
            if filing is None or filing["shares"] is None or (today - _d(filing["filed"])).days > STALE_DAYS:
                continue
            cap = filing["shares"] * self.close[i, col]
            if not cap > self.cfg.finder_min_mcap:
                continue
            keys, moves = self.reactions[col]
            k = bisect_right(keys, i)
            recent = k and i - keys[k - 1] <= REACTION_SESSIONS
            end = filing["period_end"]
            current = end is not None and (today - end).days <= STALE_DAYS
            row = {"ticker": self.tickers[col], "col": col, "market_cap": cap, "turnover": self.turnover[i, col],
                   "last_release": self.sessions[keys[k - 1]].date() if recent else None,
                   "earnings_reaction": moves[k - 1] if recent else None, "filed": filing["filed"], "period_end": end}
            row |= {s: filing[s] if current or s == "dilution" else None for s in FILED}
            rows.append(row)
        df = pd.DataFrame(rows, columns=["ticker", "col", "market_cap", "turnover", "last_release",
                                         "earnings_reaction", "filed", "period_end", *FILED])
        c = df["col"].to_numpy(int)
        df["rs_spy"] = self.adj[i, c] / self.adj[i - 126, c] - self.spy[i] / self.spy[i - 126]
        df["rs_sector"] = self.adj[i, c] / self.adj[i - 63, c] - self.fund[i, c] / self.fund[i - 63, c]
        df["from_high"] = self.adj[i, c] / self.high[i, c] - 1
        df[NAMES] = df[NAMES].astype("float64").replace([np.inf, -np.inf], np.nan)
        df["completeness"] = df[NAMES].notna().mean(axis=1)
        return df.drop(columns="col").reset_index(drop=True)

    def unknown_size(self, i: int) -> list[str]:
        """Liquid stocks left out because no recent filing gives a share count."""
        kept_out, today = [], self.sessions[i].date()
        for col in np.flatnonzero(self.turnover[i] > self.cfg.finder_min_turnover):
            n = bisect_right(self.filed_days[col], (today - timedelta(days=1)).isoformat())
            f = self.filings[col][n - 1] if n else None
            if f is None or f["shares"] is None or (today - _d(f["filed"])).days > STALE_DAYS:
                kept_out.append(self.tickers[col])
        return kept_out

    def forward(self, i: int, tickers: list[str], horizon: int) -> pd.DataFrame:
        """Return from the close of the next session to the close `horizon` sessions later."""
        c = [self._column[t] for t in tickers]
        a, b = i + 1, i + 1 + horizon
        stock = self.adj[b, c] / self.adj[a, c] - 1
        return pd.DataFrame({"stock_return": stock, "spy_return": self.spy[b] / self.spy[a] - 1})

    def swing(self, i: int, ticker: str) -> float | None:
        """Typical (one standard deviation) 20-day move against SPY, from the last 126 sessions."""
        a = self.adj[i - 126:i + 1, self._column[ticker]]
        daily = np.diff(np.log(a)) - np.diff(np.log(self.spy[i - 126:i + 1]))
        return float(np.nanstd(daily) * np.sqrt(20)) if np.isfinite(daily).sum() > 60 else None

    @property
    def _column(self):
        if not hasattr(self, "_columns"):
            self._columns = {t: n for n, t in enumerate(self.tickers)}
        return self._columns


def scaled(df: pd.DataFrame) -> np.ndarray:
    """Each signal as its rank among that day's stocks, from -0.5 to +0.5. A missing value
    is 0, the middle: it moves the chance neither way and lowers the shown completeness."""
    return (df[NAMES].rank(pct=True) - 0.5).fillna(0.0).to_numpy()
