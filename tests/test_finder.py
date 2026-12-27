"""The finder on made-up prices and filings. No test touches the network."""
import json
from dataclasses import replace
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from rnings.clock import UTC, from_db, session_after, session_close, to_db
from rnings.config import Config
from rnings.finder import cache, fetch, live, model
from rnings.finder.signals import NAMES, Market, filed_signals, scaled
from rnings.sources import Sec, SourceError
from rnings.web import create_app

LAST = date(2026, 12, 24)


def quarter(y, q):
    start = date(y, 3 * q - 2, 1)
    end = date(y + q // 4, 3 * q % 12 + 1, 1) - timedelta(days=1)
    return start, end


def facts(quarters=8, first=2023, growth=0.05, shares=1e9):
    """Quarterly filer; the fourth quarter only exists inside the full year."""
    out = {k: [] for k in ("Revenues", "OperatingIncomeLoss", "NetIncomeLoss", "NetCashProvidedByUsedInOperatingActivities",
                           "PaymentsToAcquirePropertyPlantAndEquipment", "WeightedAverageNumberOfDilutedSharesOutstanding",
                           "Assets", "AccountsReceivableNetCurrent", "InventoryNet", "EntityCommonStockSharesOutstanding")}
    ytd = 0
    for n in range(quarters):
        y, q = first + n // 4, n % 4 + 1
        start, end = quarter(y, q)
        filed = (end + timedelta(days=40)).isoformat()
        jan, end = date(y, 1, 1).isoformat(), end.isoformat()
        sales = 100 * (1 + growth) ** n
        ytd = sales if q == 1 else ytd + sales
        for name, share in (("Revenues", 1), ("OperatingIncomeLoss", .2), ("NetIncomeLoss", .1)):
            if q < 4:
                out[name].append([start.isoformat(), end, sales * share, filed])
            if q > 1:
                out[name].append([jan, end, ytd * share, filed])
        out["NetCashProvidedByUsedInOperatingActivities"].append([jan, end, ytd * .3, filed])
        out["PaymentsToAcquirePropertyPlantAndEquipment"].append([jan, end, ytd * .05, filed])
        out["WeightedAverageNumberOfDilutedSharesOutstanding"].append([start.isoformat(), end, shares * 1.01 ** n, filed])
        for name, v in (("Assets", 1000), ("AccountsReceivableNetCurrent", sales), ("InventoryNet", 50),
                        ("EntityCommonStockSharesOutstanding", shares)):
            out[name].append([None, end, v, filed])
    return out


# --- Signals from filings ----------------------------------------------------

def test_filed_signals_values():
    rows = filed_signals(facts(), [])
    last = rows[-1]  # fourth quarter: full year minus nine months
    yearly = 1.05 ** 4 - 1
    assert last["period_end"] == date(2024, 12, 31)
    assert last["revenue_growth"] == pytest.approx(yearly)
    assert last["margin_trend"] == pytest.approx(0, abs=1e-9)
    assert last["receivables_gap"] == pytest.approx(0, abs=1e-9)
    assert last["inventory_gap"] == pytest.approx(-yearly)
    assert last["dilution"] == pytest.approx(1.01 ** 4 - 1)
    sales = sum(100 * 1.05 ** n for n in range(4, 8))
    assert last["cash_vs_profit"] == pytest.approx(sales * (.3 - .05 - .1) / 1000)
    # Second quarter: last twelve months = year + this half - last half
    sales = sum(100 * 1.05 ** n for n in range(2, 6))
    assert rows[5]["cash_vs_profit"] == pytest.approx(sales * .15 / 1000)


def test_filings_count_from_filing_date_not_quarter_end():
    rows = filed_signals(facts(), [])
    for r in rows:
        assert r["filed"] > (r["period_end"].isoformat() if r["period_end"] else "")
    early = filed_signals({k: [x for x in v if x[3] <= "2024-06-01"] for k, v in facts().items()}, [])
    # Later filings, including restatements, change nothing about earlier days.
    changed = facts()
    changed["Revenues"].append(["2024-01-01", "2024-03-31", 999.0, "2025-06-01"])
    assert filed_signals(changed, [])[:len(early)] == early


def test_split_does_not_look_like_dilution():
    f = facts()
    for name in ("WeightedAverageNumberOfDilutedSharesOutstanding", "EntityCommonStockSharesOutstanding"):
        f[name] = [[a, b, v * (4 if filed >= "2024-07-01" else 1), filed] for a, b, v, filed in f[name]]
    rows = filed_signals(f, [("2024-07-01", 4.0)])
    assert rows[-1]["dilution"] == pytest.approx(1.01 ** 4 - 1)
    assert {round(r["shares"]) for r in rows} == {4_000_000_000}


def test_share_count_in_wrong_unit_is_missing():
    f = facts()
    name = "WeightedAverageNumberOfDilutedSharesOutstanding"
    f[name] = [[a, b, v / (1000 if filed < "2024-01-01" else 1), filed] for a, b, v, filed in f[name]]
    assert filed_signals(f, [])[-2]["dilution"] is None


def test_missing_lines_stay_missing():
    f = facts()
    f["Assets"].append(["2024-01-01", "2024-03-31", 5.0, "2024-05-10"])  # a stray figure with a start date
    del f["InventoryNet"], f["PaymentsToAcquirePropertyPlantAndEquipment"]
    last = filed_signals(f, [])[-1]
    assert last["inventory_gap"] is None and last["cash_vs_profit"] is None
    assert last["revenue_growth"] is not None


# --- A small market ----------------------------------------------------------

SPLIT = "T01"


def sessions():
    days, day = [], LAST
    from rnings.clock import previous_session
    while len(days) < 420:
        days.append(day)
        day = previous_session(day)
    return pd.DatetimeIndex(days[::-1])


def prices(index, rng, volume=1e7, drift=0.0):
    p = 50 * np.exp(np.cumsum(rng.normal(drift, 0.01, len(index))))
    return pd.DataFrame({"close": p, "adj_close": p, "volume": volume, "split": 1.0}, index=index)


@pytest.fixture
def store():
    c, index, rng = cache.connect(":memory:"), sessions(), np.random.default_rng(1)
    at = to_db(session_close(LAST) + timedelta(hours=2))
    for t in ["SPY", "XLK"]:
        cache.put(c, "prices", ticker=t, data=cache.pack_prices(prices(index, rng)), sessions=420, source="test", fetched_at=at)
    for n in range(12):
        t = f"T{n:02d}"
        df = prices(index, rng, volume=1e7 if n else 1e3)  # T00 is too thinly traded
        cache.put(c, "prices", ticker=t, data=cache.pack_prices(df), sessions=420, source="test", fetched_at=at)
        release = to_db(datetime(2026, 11, 5, 21, 30, tzinfo=UTC))  # after the close
        cache.put(c, "companies", cik=n + 1, ticker=t, name=f"Test {n}", sic="7372" if n != 7 else None, exchange="Nasdaq",
                  releases_json=json.dumps([release]), last_report_filed="2026-11-09", full_history=1, source="test")
        cache.put(c, "facts", cik=n + 1, source="test",
                  data=cache.pack_json(facts(15, growth=n / 100, shares=1e9 if n != 2 else 1e5)))  # T02 is too small
    yield c
    c.close()


@pytest.fixture
def market(store, cfg):
    return Market(store, cfg, processes=1)


def test_universe_limits(market, store, cfg):
    names = set(market.at(419)["ticker"])
    assert "T00" not in names and "T02" not in names and len(names) == 10
    looser = replace(cfg, finder_min_turnover=1.0, finder_min_mcap=1.0)
    assert len(Market(store, looser, processes=1).at(419)) == 12


def test_signals_use_only_the_past(market, store, cfg):
    i = 380
    before = market.at(i)
    for t in ["SPY", "XLK"] + market.tickers:
        df = cache.prices(store, t)
        df.iloc[i + 1:, :2] *= 3
        cache.put(store, "prices", ticker=t, data=cache.pack_prices(df), sessions=420, source="test")
    for n in range(12):
        f = facts(15, growth=n / 100, shares=1e9 if n != 2 else 1e5)
        later = market.sessions[i].date().isoformat()
        cache.put(store, "facts", cik=n + 1, source="test", data=cache.pack_json(
            {k: [[a, b, v if filed < later else v * 9, filed] for a, b, v, filed in rows] for k, rows in f.items()}))
    pd.testing.assert_frame_equal(before, Market(store, cfg, processes=1).at(i))


def test_filing_counts_only_from_the_next_day(market):
    filed = market.filings[1][-1]["filed"]
    i = int(np.searchsorted(market.sessions, pd.Timestamp(filed)))
    assert market.sessions[i].date().isoformat() == filed
    assert market.at(i).set_index("ticker").at["T01", "filed"] < filed
    assert market.at(i + 1).set_index("ticker").at["T01", "filed"] == filed


def test_earnings_reaction_after_close_is_next_day(market):
    i = int(np.searchsorted(market.sessions, pd.Timestamp("2026-11-06")))
    col = market.tickers.index("T05")
    expected = market.adj[i, col] / market.adj[i - 1, col] - market.spy[i] / market.spy[i - 1]
    row = market.at(419).set_index("ticker").loc["T05"]
    assert row["earnings_reaction"] == pytest.approx(expected)
    assert np.isnan(market.at(i - 1).set_index("ticker").at["T05", "earnings_reaction"])


def test_missing_signal_is_neutral_and_lowers_completeness(market):
    df = market.at(419)
    df.loc[0, "inventory_gap"] = np.nan
    assert scaled(df)[0, NAMES.index("inventory_gap")] == 0
    assert np.abs(scaled(df)).max() <= 0.5


def test_unknown_industry_has_no_sector_signal(market):
    df = market.at(419).set_index("ticker")
    assert np.isnan(df.at["T07", "rs_sector"]) and np.isfinite(df.at["T06", "rs_sector"])


def test_forward_starts_at_next_close(market):
    f = market.forward(300, ["T03"], 20)
    col = market.tickers.index("T03")
    assert f["stock_return"][0] == pytest.approx(market.adj[321, col] / market.adj[301, col] - 1)


# --- Model -------------------------------------------------------------------

def fake_panel(strength, days=110, stocks=60, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for d in range(days):
        x = rng.normal(size=(stocks, len(NAMES)))
        excess = strength * x[:, 0] + rng.normal(size=stocks)
        f = pd.DataFrame(x, columns=NAMES)
        f.insert(0, "i", 252 + d * model.STEP)
        f["ticker"] = [f"S{n}" for n in range(stocks)]
        f["stock_return"], f["spy_return"], f["beat"] = excess * .05, 0.0, (excess > 0).astype(float)
        rows.append(f)
    return pd.concat(rows, ignore_index=True)


def test_gap_between_training_and_test():
    for j in range(252, 700, 7):
        for i in range(j, 700):
            assert model.known_by(j, i) == (i - (j + 21) >= 20)


def test_later_outcomes_never_reach_earlier_scores():
    df = fake_panel(0.5)
    cut = 252 + 80 * model.STEP
    changed = df.copy()
    late = ~changed["i"].map(lambda j: model.known_by(j, cut))
    changed.loc[late, "beat"] = 1 - changed.loc[late, "beat"]
    a, b = (model.walk_forward(x, list(range(len(NAMES)))) for x in (df, changed))
    early = df["i"] <= cut
    pd.testing.assert_frame_equal(a[early], b[early])
    assert not np.allclose(a["chance"][~early], b["chance"][~early])


def test_model_finds_a_real_effect_and_not_noise():
    names = list(range(len(NAMES)))
    for strength, found in ((0.5, True), (0.0, False)):
        df = fake_panel(strength)
        r = model.walk_forward(df, names)
        t = df[r["chance"].notna()]
        q = model.quality(t, r["chance"].loc[t.index], r["base"].loc[t.index])
        assert (q["gain_t"] > 2 and q["rank_t"] > 2) == found
        if found:  # chances mean what they say
            for row in model.levels(r["chance"].to_numpy(), df["beat"].to_numpy(), df["i"].to_numpy()):
                if row["cases"] > 300:
                    assert row["hit_rate"] == pytest.approx(row["average_chance"], abs=0.08)


def test_backwards_score_gives_base_rate_not_a_flipped_signal():
    x = np.linspace(-1, 1, 400)
    slope, shift = model.fit_calibration(x, (x < 0).astype(float))
    assert slope == 0 and model.sigmoid(shift) == pytest.approx(0.5)


def table(cases, hit):
    return [{"side": s, "low": a, "high": b, "cases": cases, "days": 9, "hit_rate": hit}
            for s in ("up", "down") for a, b in zip(model.LEVELS, model.LEVELS[1:])]


@pytest.mark.parametrize("chance,cases,hit,side,status", [
    (0.50, 500, .6, "up", "no_edge"), (0.55, 500, .6, "up", "no_edge"), (0.46, 500, .6, "down", "no_edge"),
    (0.60, 500, .6, "up", "signal"), (0.60, 99, .6, "up", "not_enough_data"), (0.60, 100, .6, "up", "signal"),
    (0.38, 500, .6, "down", "signal"), (0.60, 500, .49, "up", "no_edge"), (0.60, 0, None, "up", "not_enough_data")])
def test_confidence_rules(chance, cases, hit, side, status):
    c = model.confidence(chance, table(cases, hit))
    assert (c.side, c.status) == (side, status)
    assert c.percent == pytest.approx(max(chance, 1 - chance))  # never boosted


def test_costs_and_turnover():
    df = pd.DataFrame({"i": [1, 1, 2, 2], "ticker": ["A", "B", "A", "B"], "stock_return": [.1, 0, .1, 0], "spy_return": 0.0})
    r = model.portfolio(df, pd.Series([True, False, False, True]), 0.001)
    assert r["gross"] == pytest.approx(.05)
    assert r["net"] == pytest.approx(.05 - .001 * (1 + 2) / 2)
    short = model.portfolio(df, pd.Series([True, False, False, True]), 0.001, short=True)
    assert short["net"] == pytest.approx(-.05 - .0015)


# --- Log, scoring and page ---------------------------------------------------

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)


def a_model(slope=1.0, cases=500, hit=.6):
    weights = dict.fromkeys(NAMES, 0.0) | {"rs_spy": 2.0, "dilution": -1.0}
    return {"weights": weights, "intercept": 0.0, "slope": slope, "shift": 0.0, "levels": table(cases, hit)}


def report():
    p = {"net": .001, "t_net": .5}
    return {"edge": False, "first_test": "2020-01-02", "last_test": "2026-11-20", "cases": 1000, "test_days": 60, "base_rate": .48,
            "levels": [r | {"hits": 1, "average_chance": .6} for r in table(50, .6)],
            "portfolios": dict.fromkeys(["model_top_tenth", "simple_top_tenth", "model_top_vs_all", "simple_top_vs_all",
                                         "model_bottom_tenth", "simple_bottom_tenth", "all_stocks"], p)}


def test_log_is_once_per_session_and_locked(market, conn):
    live.save_model(conn, LAST, a_model(), report())
    first = live.log_today(conn, market, lambda: NOW)
    assert first["logged"] == 10 and first["signal"] > 0
    assert live.log_today(conn, market, lambda: NOW)["logged"] == 0
    row = conn.execute("SELECT * FROM finder_predictions LIMIT 1").fetchone()
    assert (row["entry_session"], row["exit_session"]) == ("2026-12-28", session_after(LAST, 21).isoformat())
    for sql in ("UPDATE finder_predictions SET chance = 1", "DELETE FROM finder_predictions"):
        with pytest.raises(Exception, match="locked"):
            conn.execute(sql)


def test_late_list_is_refused(market, conn):
    live.save_model(conn, LAST, a_model(), report())
    with pytest.raises(SystemExit, match="late"):
        live.log_today(conn, market, lambda: datetime(2026, 12, 28, 21, tzinfo=UTC))


def test_scoring_waits_and_leaves_missing_open(market, store, conn):
    live.save_model(conn, LAST, a_model(), report())
    live.log_today(conn, market, lambda: NOW)
    assert live.score_due(conn, store, lambda: NOW) == {"scored": 0, "due_but_price_missing": 0}
    end = session_after(LAST, 21)
    later = session_close(end) + timedelta(days=1)
    assert live.score_due(conn, store, lambda: later) == {"scored": 0, "due_but_price_missing": 10}
    index = pd.DatetimeIndex([session_after(LAST, 1), end])
    for t, stop in (("SPY", 1.1), ("T03", 1.2), ("T04", 1.0)):
        df = pd.DataFrame({"close": 1.0, "adj_close": [1.0, stop], "volume": 1.0, "split": 1.0}, index=index)
        cache.put(store, "prices", ticker=t, data=cache.pack_prices(df), sessions=2, source="test", fetched_at=to_db(later))
    assert live.score_due(conn, store, lambda: later) == {"scored": 2, "due_but_price_missing": 8}
    got = {r["ticker"]: r["beat"] for r in conn.execute(
        "SELECT p.ticker, o.beat FROM finder_outcomes o JOIN finder_predictions p ON p.id = o.prediction_id")}
    assert got == {"T03": 1, "T04": 0}
    assert live.page(conn, lambda: later)["overdue"] == 8


def test_page_states(tmp_path, market):
    from rnings.db import connect
    cfg = Config(db_path=str(tmp_path / "x.db"))
    web = TestClient(create_app(cfg, now=lambda: NOW))
    assert "No tested model yet" in web.get("/finder").text
    conn = connect(cfg.db_path)
    live.save_model(conn, LAST, a_model(slope=0.0), report())
    live.log_today(conn, market, lambda: NOW)
    text = web.get("/finder").text
    assert text.count("No stock qualifies today") == 2 and "No proven edge" in text
    conn.close()


def test_page_shows_signals(tmp_path, market):
    from rnings.db import connect
    cfg = Config(db_path=str(tmp_path / "x.db"))
    conn = connect(cfg.db_path)
    live.save_model(conn, LAST, a_model(), report())
    live.log_today(conn, market, lambda: NOW)
    data = live.page(conn, lambda: NOW)
    top = data["up"][0]
    assert top["percent"] > .55 and 1 <= len(top["d"]["reasons"]) <= 3
    assert all("6-month" in r or "diluted" in r for r in top["d"]["reasons"])  # only signals with weight
    text = TestClient(create_app(cfg, now=lambda: NOW)).get("/finder").text
    assert top["ticker"] in text and "Past hit rate" in text and "missing" in text
    conn.close()


# --- Downloads ---------------------------------------------------------------

def test_last_finished_session():
    assert fetch.last_finished_session(NOW) == LAST
    assert fetch.last_finished_session(datetime(2026, 12, 24, 18, 30, tzinfo=UTC)) == date(2026, 12, 23)  # early close 18:00
    assert fetch.last_finished_session(datetime(2026, 12, 24, 19, 1, tzinfo=UTC)) == LAST


def test_failed_price_download_is_recorded_not_filled(monkeypatch):
    monkeypatch.setattr(fetch.time, "sleep", lambda s: None)
    c = cache.connect(":memory:")

    def get(ticker):
        if ticker == "BAD":
            raise SourceError("no prices")
        return prices(sessions(), np.random.default_rng(0))

    errors = fetch.prices(c, ["OK", "BAD"], LAST, get=get)
    assert len(errors) == 1 and "BAD" in errors[0]
    assert cache.prices(c, "BAD") is None and len(cache.prices(c, "OK")) == 420
    assert c.execute("SELECT error FROM prices WHERE ticker = 'BAD'").fetchone()[0]


def test_company_reads_ticker_and_release_times():
    import httpx
    reply = {"tickers": ["ABC-W", "ABC"], "exchanges": ["OTC", "NYSE"], "sic": "7372", "name": "Abc", "filings": {
        "files": [], "recent": {"form": ["8-K", "8-K", "10-Q"], "items": ["2.02,9.01", "5.02", ""],
                                "acceptanceDateTime": ["2026-10-29T20:05:00.000Z"] * 3, "filingDate": ["2026-10-29"] * 3}}}
    c = cache.connect(":memory:")
    fetch.company(c, Sec(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=reply)), sleep=lambda s: None), 1, True)
    row = c.execute("SELECT * FROM companies").fetchone()
    assert row["ticker"] == "ABC" and len(json.loads(row["releases_json"])) == 1 and row["last_report_filed"] == "2026-10-29"
    assert from_db(row["fetched_at"]) and row["source"] == fetch.SEC_SOURCE
