"""Questions 1-7. Each answer is a cell: a value with its source and times, or
missing with a reason. A value worked out from a missing one is missing too.
The stock page and the model read the same cells."""
from datetime import date, datetime, timedelta
from functools import cached_property

from . import asof
from .clock import previous_session
from .config import Config
from .gaps import close_to_close, opening_gap
from .sources import ALPACA_BARS, FINNHUB, SEC

MIN_VALUATION_POINTS = 12


def missing(reason: str) -> dict:
    return {"value": None, "missing_reason": reason}


def cell(row, value, reason: str = "not_provided_by_source", source: str | None = None,
         available_at: str | None = None) -> dict:
    if row is None:
        return missing("not_collected")
    out = {"value": value, "source": source or row["source"], "fetched_at": row["fetched_at"],
           "available_at": available_at or row["fetched_at"]}
    return out | {"missing_reason": reason} if value is None else out


def derive(fn, *cells: dict, reason: str = "cannot_be_calculated") -> dict:
    """fn(values); missing when any part is missing or fn returns None."""
    for c in cells:
        if c["value"] is None:
            return missing(c["missing_reason"])
    value = fn(*(c["value"] for c in cells))
    if value is None:
        return missing(reason)
    sources = dict.fromkeys(s for c in cells for s in c["source"].split("+"))
    return {"value": value, "source": "+".join(sources), "fetched_at": max(c["fetched_at"] for c in cells),
            "available_at": max(c["available_at"] for c in cells)}


def surprise(actual: float, estimate: float) -> float | None:
    """Distance from the estimate, relative to its size. Works for losses too."""
    return (actual - estimate) / abs(estimate) if estimate else None


def growth(new: float, old: float) -> float | None:
    """Growth from zero or from a loss has no meaningful percentage."""
    return new / old - 1 if old > 0 else None


class Answers:
    def __init__(self, conn, cfg: Config, calendar_row, at: datetime, session: date):
        """`at`: nothing fetched later is used. `session`: the trading day that counts as today."""
        self.conn, self.cfg, self.row, self.at, self.session = conn, cfg, calendar_row, at, session
        self.ticker = calendar_row["ticker"]
        self.report_date = date.fromisoformat(calendar_row["report_date"])

    # --- building blocks ---

    @cached_property
    def history(self):
        return asof.history(self.conn, self.ticker, self.at)

    def _rows(self, table, order):
        return asof.history_rows(self.conn, self.history["id"], table, order) if self.history else []

    @cached_property
    def past(self) -> list:
        """Earlier reports, newest first. Only those whose reaction day is over."""
        return [r for r in self._rows("past_reports", "report_date DESC")
                if r["report_date"] < self.report_date.isoformat()
                and (r["reaction_session"] is None or r["reaction_session"] < self.session.isoformat())]

    @cached_property
    def last_report(self):
        """The report one quarter back, or None when it is not certain that it is that one."""
        r = self.past[0] if self.past else None
        return r if r and (self.report_date - date.fromisoformat(r["report_date"])).days <= 135 else None

    @cached_property
    def results(self) -> dict:
        return {(r["fiscal_year"], r["fiscal_quarter"]): r for r in self._rows("quarter_results", "id")}

    def _result(self, quarters_back: int):
        n = self.row["fiscal_year"] * 4 + self.row["fiscal_quarter"] - 1 - quarters_back
        return self.results.get((n // 4, n % 4 + 1))

    def _result_cell(self, quarters_back: int, column: str) -> dict:
        r = self._result(quarters_back)
        return cell(self.history, r and r[column], "not_provided_by_source" if r else "quarter_not_found", FINNHUB)

    def _revenue_cell(self, quarters_back: int) -> dict:
        """Actual revenue from SEC filings, matched on when the quarter ended."""
        rows = {date.fromisoformat(r["period_end"]): r for r in self._rows("quarter_revenue", "period_end")}
        if not rows:
            return cell(self.history, None, "quarter_not_found", SEC)
        latest = max(rows)
        # A quarter that ended 95 to 190 days before the report is the one before it.
        if not 95 <= (self.report_date - latest).days <= 190:
            return cell(self.history, None, "last_quarter_not_filed", SEC)
        target = latest - timedelta(days=round(91.3 * (quarters_back - 1)))
        match = next((r for end, r in rows.items() if abs((end - target).days) <= 20), None)
        return cell(self.history, match and match["value"], "quarter_not_found", SEC)

    @cached_property
    def eps_estimate(self):
        return cell(self.row, self.row["eps_estimate"])

    @cached_property
    def revenue_estimate(self):
        return cell(self.row, self.row["revenue_estimate"])

    @cached_property
    def implied_move(self):
        o = asof.option(self.conn, self.row["event_id"], self.at, self.session)
        return cell(o, o and o["implied_move"], o and o["missing_reason"])

    @cached_property
    def guidance(self) -> list:
        return asof.guidance(self.conn, self.ticker, self.at)

    # --- 1. last quarter against estimates ---

    @cached_property
    def q1(self) -> dict:
        out = {}
        for m in ("eps", "revenue"):
            actual, estimate = self._result_cell(1, f"{m}_actual"), self._result_cell(1, f"{m}_estimate")
            out |= {f"{m}_actual": actual, f"{m}_estimate": estimate,
                    f"{m}_surprise": derive(surprise, actual, estimate, reason="estimate_was_zero")}
            out[f"{m}_guidance"] = self._guidance_with_report(m)
        return out

    def _guidance_with_report(self, metric: str) -> dict:
        """Guidance midpoint against the consensus for the same period."""
        if self.last_report is None:
            return missing("last_report_not_found")
        day = date.fromisoformat(self.last_report["report_date"])
        g = next((g for g in self.guidance if g["metric"] == metric
                  and 0 <= (date.fromisoformat(g["given_on"]) - day).days <= 1), None)
        if g is None:
            return missing("not_entered")
        value = None if g["consensus"] is None else surprise((g["low"] + g["high"]) / 2, g["consensus"])
        return cell(g, value, "consensus_not_entered")

    # --- 2. last earnings day ---

    def _move(self, report, fn, column) -> dict:
        if report is None:
            return missing("last_report_not_found" if self.history else "not_collected")
        value = fn(report["entry_close"], report[column])
        return cell(self.history, value, report["missing_reason"] or "price_missing", ALPACA_BARS)

    @cached_property
    def q2(self) -> dict:
        r = self.last_report
        gap = self._move(r, opening_gap, "reaction_open")
        close = self._move(r, close_to_close, "reaction_close")
        o = asof.implied_move_before(self.conn, self.ticker, r["reaction_session"], self.at) \
            if r and r["reaction_session"] else None
        implied = cell(o, o["implied_move"], o["missing_reason"]) if o else missing("no_snapshot_from_that_time")

        def ratio(move, expected):
            return abs(move) / expected if expected else None

        return {"gap": gap, "close_to_close": close, "implied_move": implied,
                "gap_vs_implied": derive(ratio, gap, implied), "close_vs_implied": derive(ratio, close, implied)}

    # --- 3. during the quarter ---

    @cached_property
    def sector(self) -> str | None:
        return self.history["sector_etf"] if self.history else None

    def _return_since_report(self, ticker: str | None) -> dict:
        """From the close of the last reaction day to yesterday's close."""
        r = self.last_report
        if r is None or r["reaction_session"] is None:
            return missing("last_report_not_found")
        if ticker is None:
            return missing("sector_unknown")
        bars = {b["session"]: b for b in asof.bars(self.conn, ticker, self.at, self.cfg.price_days)}
        start, end = bars.get(r["reaction_session"]), bars.get(previous_session(self.session).isoformat())
        if start is None or end is None:
            return missing("price_missing")
        return derive(lambda a, b: b / a - 1, *(cell(b, b["close"], available_at=b["available_at"]) for b in (start, end)))

    def _revision(self, column: str) -> dict:
        """Change of the estimate since the first one we saved after the last report."""
        if self.last_report is None:
            return missing("last_report_not_found")
        since = date.fromisoformat(self.last_report["reaction_session"] or self.last_report["report_date"])
        track = asof.estimate_track(self.conn, self.row["event_id"], column, since, self.at)
        if len({t["fetched_at"][:10] for t in track}) < 2:
            return missing("needs_two_days_of_snapshots")
        out = derive(lambda first, now: surprise(now, first), cell(track[0], track[0]["value"]),
                     cell(track[-1], track[-1]["value"]))
        return out | {"since": track[0]["fetched_at"]}

    def _guidance_change(self, metric: str) -> dict:
        """Newest guidance given between the reports against the one before it for the same period."""
        if self.last_report is None:
            return missing("last_report_not_found")
        day = date.fromisoformat(self.last_report["report_date"]) + timedelta(days=1)
        new = next((g for g in self.guidance if g["metric"] == metric and g["given_on"] > day.isoformat()), None)
        if new is None:
            return missing("not_entered")
        old = next((g for g in self.guidance if g["metric"] == metric and g["period"] == new["period"]
                    and g["given_on"] < new["given_on"]), None)
        if old is None:
            return missing("no_earlier_guidance_entered")
        return derive(surprise, *(cell(g, (g["low"] + g["high"]) / 2) for g in (new, old)))

    @cached_property
    def q3(self) -> dict:
        stock, sector = self._return_since_report(self.ticker), self._return_since_report(self.sector)
        return {"stock_return": stock, "sector_return": sector,
                "return_vs_sector": derive(lambda a, b: a - b, stock, sector),
                "eps_revision": self._revision("eps_estimate"), "revenue_revision": self._revision("revenue_estimate"),
                "eps_guidance_change": self._guidance_change("eps"),
                "revenue_guidance_change": self._guidance_change("revenue")}

    @cached_property
    def news(self) -> list:
        since = date.fromisoformat(self.last_report["report_date"]) if self.last_report \
            else self.session - timedelta(days=90)
        return asof.news(self.conn, self.ticker, since, self.at)

    # --- 4. now ---

    @cached_property
    def q4(self) -> dict:
        return {"eps_estimate": self.eps_estimate, "revenue_estimate": self.revenue_estimate,
                "implied_move": self.implied_move}

    # --- 5. stronger or weaker: three signals, kept apart ---

    @cached_property
    def q5(self) -> dict:
        year_ago = {"eps": self._result_cell(4, "eps_actual"), "revenue": self._revenue_cell(4)}
        last = {"eps": self._result_cell(1, "eps_actual"), "revenue": self._revenue_cell(1)}
        before = {"eps": self._result_cell(5, "eps_actual"), "revenue": self._revenue_cell(5)}
        now = {"eps": self.eps_estimate, "revenue": self.revenue_estimate}
        out = {}
        for m in ("eps", "revenue"):
            expected = derive(growth, now[m], year_ago[m], reason="year_ago_not_positive")
            actual = derive(growth, last[m], before[m], reason="year_ago_not_positive")
            out |= {f"{m}_expected_growth": expected, f"{m}_last_growth": actual,
                    f"{m}_growth_change": derive(lambda a, b: a - b, expected, actual)}
        return out | {"eps_revision": self.q3["eps_revision"], "revenue_revision": self.q3["revenue_revision"]}

    # --- 6. priced in ---

    @cached_property
    def valuation(self) -> dict:
        points = self._rows("valuation_points", "session")
        now = next((p for p in points if p["latest"]), None)
        _, bar = asof.dollar_volume(self.conn, self.ticker, self.at, self.session, 1)
        if now is None or bar is None:
            pe = missing("price_missing" if self.history else "not_collected")
        else:
            same_day = next((b for b in asof.bars(self.conn, self.ticker, self.at, self.cfg.price_days)
                             if b["session"] == now["session"]), None)
            if same_day is None or abs(same_day["close"] / now["price"] - 1) > 0.005:
                pe = missing("prices_rescaled_since_look_up")  # a split: EPS is on the old share count
            else:
                eps = cell(self.history, now["eps_ttm"], "not_in_filings", SEC)
                pe = derive(lambda price, e: price / e if e > 0 else None,
                            cell(bar, bar["close"], available_at=bar["available_at"]), eps, reason="company_makes_a_loss")
        past = [p["price"] / p["eps_ttm"] for p in points if not p["latest"] and p["eps_ttm"] and p["eps_ttm"] > 0]
        if len(past) < MIN_VALUATION_POINTS:
            share = missing("too_little_history" if pe["value"] is not None else pe["missing_reason"])
        else:
            share = derive(lambda now, _: sum(p < now for p in past) / len(past), pe,
                           cell(self.history, len(past), source=f"{SEC}+{ALPACA_BARS}"))
        return {"pe": pe, "pe_percentile": share, "months": len(past),
                "median": sorted(past)[len(past) // 2] if past else None}

    @cached_property
    def q6(self) -> dict:
        return {"return_vs_sector": self.q3["return_vs_sector"], "eps_revision": self.q3["eps_revision"],
                "revenue_revision": self.q3["revenue_revision"], "pe": self.valuation["pe"],
                "pe_percentile": self.valuation["pe_percentile"]}

    @property
    def priced_in_note(self) -> str | None:
        """Shown on the page only; the model never sees it."""
        run, rev = self.q6["return_vs_sector"]["value"], self.q6["eps_revision"]["value"]
        if run is None or rev is None:
            return None
        if run > 0.05 and rev < 0.01:
            return "The price ran ahead of its sector while EPS estimates did not rise."
        if run < -0.05 and rev > -0.01:
            return "The price fell behind its sector while EPS estimates held up."
        return "Price and EPS estimates do not clearly disagree."

    # --- 7. past reactions ---

    @cached_property
    def q7(self) -> list[dict]:
        out = []
        for r in self.past:
            day = date.fromisoformat(r["report_date"])
            match = next((q for q in self.results.values() if q["report_date"]
                          and abs((date.fromisoformat(q["report_date"]) - day).days) <= 4), None)
            if match is None and r["period_end"]:
                end = date.fromisoformat(r["period_end"])
                match = next((q for q in self.results.values() if q["report_date"] is None and q["period_end"]
                              and abs((date.fromisoformat(q["period_end"]) - end).days) <= 20), None)
            eps = None
            if match and match["eps_actual"] is not None and match["eps_estimate"] is not None:
                eps = (match["eps_actual"] > match["eps_estimate"]) - (match["eps_actual"] < match["eps_estimate"])
            out.append({"report_date": r["report_date"], "timing": r["timing"], "time_source": r["time_source"],
                        "eps": eps, "gap": opening_gap(r["entry_close"], r["reaction_open"]),
                        "close_to_close": close_to_close(r["entry_close"], r["reaction_close"]),
                        "missing_reason": r["missing_reason"]})
        return out

    @cached_property
    def q7_summary(self) -> dict:
        gaps = [r["gap"] for r in self.q7 if r["gap"] is not None]
        beats = [r["eps"] for r in self.q7 if r["eps"] is not None]

        def share(rows, test, source):
            n = len(rows)
            return cell(self.history, sum(map(test, rows)) / n if n else None, "no_past_reports", source)

        return {"up_share": share(gaps, lambda g: g > 0, ALPACA_BARS), "gap_count": len(gaps),
                "beat_share": share(beats, lambda b: b > 0, FINNHUB), "beat_count": len(beats)}

    # --- what the model may use ---

    def inputs(self) -> dict:
        quote = asof.quote(self.conn, self.ticker, self.at, self.session)
        volume, bar = asof.dollar_volume(self.conn, self.ticker, self.at, self.session, self.cfg.volume_sessions)
        bar_at = bar and bar["available_at"]
        q1, q2, q3, q5, q6, q7 = self.q1, self.q2, self.q3, self.q5, self.q6, self.q7_summary
        found = {
            "last_price": cell(quote, quote and quote["price"], quote and quote["missing_reason"]),
            "previous_close": cell(bar, bar and bar["close"], available_at=bar_at),
            "average_dollar_volume": cell(bar, volume, "too_few_sessions", available_at=bar_at),
            "last_eps_surprise": q1["eps_surprise"], "last_revenue_surprise": q1["revenue_surprise"],
            "last_eps_guidance": q1["eps_guidance"], "last_revenue_guidance": q1["revenue_guidance"],
            "last_gap": q2["gap"], "last_close_to_close": q2["close_to_close"],
            "last_gap_vs_implied": q2["gap_vs_implied"], "last_close_vs_implied": q2["close_vs_implied"],
            "return_vs_sector": q3["return_vs_sector"],
            "eps_revision": q3["eps_revision"], "revenue_revision": q3["revenue_revision"],
            "eps_guidance_change": q3["eps_guidance_change"], "revenue_guidance_change": q3["revenue_guidance_change"],
            "eps_estimate": self.eps_estimate, "revenue_estimate": self.revenue_estimate,
            "implied_move": self.implied_move,
            "eps_growth_change": q5["eps_growth_change"], "revenue_growth_change": q5["revenue_growth_change"],
            "pe": q6["pe"], "pe_percentile": q6["pe_percentile"],
            "past_up_share": q7["up_share"], "past_beat_share": q7["beat_share"],
        }
        counts = {"past_up_share": q7["gap_count"], "past_beat_share": q7["beat_count"]}
        return {k: v | {"n": counts[k]} if k in counts else v for k, v in found.items()}


