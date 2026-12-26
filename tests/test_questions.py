import json
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from rnings import asof, history, predict, snapshot
from rnings.clock import UTC, previous_session, to_db
from rnings.config import Config
from rnings.db import add_fetch, connect, insert
from rnings.questions import Answers
from rnings.sources import Bar, EPS_CONCEPT, Filing, News, QuarterResult
from rnings.web import create_app, read_guidance
from tests.conftest import DAY, Clock, FakeAlpaca, FakeFinnhub, report, utc

LAST = date(2026, 10, 15)  # last report, after the close; reaction 16 October
CUTOFF = utc(20, 45)


class Finnhub(FakeFinnhub):
    """The report due on DAY is fiscal 2026 Q4."""
    results = [
        QuarterResult(2025, 3, date(2025, 10, 16), "amc", None, 1.00, 1.10, 100e6, 101e6),
        QuarterResult(2025, 4, date(2026, 1, 15), "amc", None, 1.25, 1.20, 110e6, 105e6),
        QuarterResult(2026, 3, LAST, "amc", None, 1.32, 1.20, 126e6, 120e6)]

    def past_results(self, ticker, start, end):
        return self.results


class Sec:
    release = datetime(2026, 10, 15, 20, 5, tzinfo=UTC)

    def cik(self, ticker):
        return 1

    def filings(self, cik, since):
        out = []
        for end, accepted in [(date(2026, 9, 30), self.release), (date(2025, 12, 31), utc(21, 5, date(2026, 1, 15))),
                              (date(2025, 9, 30), utc(20, 5, date(2025, 10, 16)))]:
            out += [Filing("8-K", None, accepted, "2.02,9.01"), Filing("10-Q", end, accepted + timedelta(hours=20), "")]
        return "3571", out

    def facts(self, cik):
        def rows(values):
            out = []
            for y, (quarter, year) in values.items():
                out += [dict(start=f"{y}-07-01", end=f"{y}-09-30", val=quarter, filed=f"{y}-10-16"),
                        dict(start=f"{y}-01-01", end=f"{y}-09-30", val=year * .75, filed=f"{y}-10-16"),
                        dict(start=f"{y}-01-01", end=f"{y}-12-31", val=year, filed=f"{y + 1}-01-16")]
            return out[:-1]  # the year 2026 has not been filed
        return {EPS_CONCEPT: rows({y: (1, 4.0) for y in range(2022, 2027)}),
                "Revenues": rows({2024: (90e6, 380e6), 2025: (100e6, 400e6), 2026: (126e6, 480e6)})}


class Alpaca(FakeAlpaca):
    def bars(self, tickers, start, end, adjustment="split"):
        out, day = [], end
        while day >= start:
            for t in tickers:
                open_ = close = 100.0
                if t == "AAA":
                    close = 80.0 if day <= LAST else 110.0
                    open_ = 88.0 if day == date(2026, 10, 16) else close
                elif t == "XLK" and day >= date(2026, 12, 1):
                    close = 105.0
                out.append(Bar(t, day, open_, max(open_, close), min(open_, close), close, 1e6))
            day = previous_session(day)
        return out

    def news(self, ticker, start):
        return [News("1", "<b>Old & new</b>", "Wire", "javascript:alert(1)", utc(12, 0, date(2026, 12, 1)))]


def collect(conn, cfg, eps=1.5, revenue=132e6, day=DAY, history_at=None, sec=None, finnhub=Finnhub):
    rows = [report("AAA", eps=eps, revenue=revenue)]
    clock = Clock(history_at or utc(17, 0, day))
    if day == DAY:
        history.run(conn, cfg, finnhub(rows), Alpaca(clock), sec or Sec(), clock, only="AAA")
    clock = Clock(utc(20, 20, day))
    snapshot.run(conn, cfg, finnhub(rows), Alpaca(clock), clock)


def answers(conn, cfg, at=CUTOFF):
    return Answers(conn, cfg, asof.next_report(conn, "AAA", at), at, DAY)


def add_guidance(conn, given_on, low, high, consensus=None, entered=utc(12), period="Q4 2026", metric="eps"):
    insert(conn, "guidance", ticker="AAA", given_on=given_on, metric=metric, period=period, low=low, high=high,
           consensus=consensus, fetch_id=add_fetch(conn, "manual", "guidance", entered))


def value(c):
    return c["value"]


def test_every_question_from_known_data(conn, cfg):
    add_guidance(conn, "2026-10-15", 1.4, 1.6, consensus=1.2)
    add_guidance(conn, "2026-12-03", 1.6, 1.7)
    collect(conn, cfg, eps=1.2, revenue=120e6, day=date(2026, 10, 19))
    collect(conn, cfg)
    a = answers(conn, cfg)
    assert value(a.q1["eps_surprise"]) == pytest.approx(0.10)
    assert value(a.q1["revenue_surprise"]) == pytest.approx(0.05)
    assert value(a.q1["eps_guidance"]) == pytest.approx(0.25)
    assert value(a.q2["gap"]) == pytest.approx(0.10)
    assert value(a.q2["close_to_close"]) == pytest.approx(0.375)
    assert a.q2["gap_vs_implied"]["missing_reason"] == "no_snapshot_from_that_time"
    assert a.sector == "XLK"
    assert value(a.q3["return_vs_sector"]) == pytest.approx(0 - 0.05)
    assert value(a.q3["eps_revision"]) == pytest.approx(0.25)
    assert value(a.q3["revenue_revision"]) == pytest.approx(0.10)
    assert value(a.q3["eps_guidance_change"]) == pytest.approx(0.10)
    assert (value(a.q4["eps_estimate"]), value(a.q4["revenue_estimate"])) == (1.5, 132e6)
    # EPS: 1.50 against 1.25 a year ago (+20%), after 1.32 against 1.00 (+32%)
    assert value(a.q5["eps_growth_change"]) == pytest.approx(-0.12)
    # Revenue: 132 against a derived fourth quarter of 100 (+32%), after 126 against 100 (+26%)
    assert value(a.q5["revenue_growth_change"]) == pytest.approx(0.06)
    assert value(a.q6["pe"]) == pytest.approx(110 / 4)
    assert value(a.q6["pe_percentile"]) == pytest.approx(15 / 18)  # no filing is recent enough in Jul-Sep
    assert [r["eps"] for r in a.q7] == [1, 1, -1]
    assert (value(a.q7_summary["up_share"]), a.q7_summary["gap_count"]) == (pytest.approx(1 / 3), 3)


def test_nothing_learned_after_the_cutoff_changes_the_inputs(conn, cfg):
    collect(conn, cfg)
    before = answers(conn, cfg).inputs()
    late = CUTOFF + timedelta(seconds=1)

    class Changed(Finnhub):
        results = [QuarterResult(2026, 3, LAST, "amc", None, 9.0, 1.0, 9e9, 1e9)]

    collect(conn, cfg, history_at=late, finnhub=Changed)
    add_guidance(conn, "2026-10-15", 5, 6, consensus=1, entered=late)
    insert(conn, "news_items", ticker="AAA", news_id="9", headline="late", publisher="", url="",
           published_at=to_db(utc(12)), fetch_id=add_fetch(conn, "test", "news", late))
    now = answers(conn, cfg)
    changed = {k for k, v in now.inputs().items() if v["value"] != before[k]["value"]}
    assert changed == set()
    assert "late" not in [n["headline"] for n in now.news]
    assert answers(conn, cfg, late + timedelta(minutes=1)).inputs()["last_eps_surprise"]["value"] == 8.0


def test_a_reports_own_result_never_reaches_its_prediction(conn, cfg):
    collect(conn, cfg)
    clean = answers(conn, cfg).inputs()

    class Leaky(Finnhub):
        results = Finnhub.results + [QuarterResult(2026, 4, DAY, "amc", None, 77.0, 1.0, 77e9, 1e9)]

    class LeakySec(Sec):
        def filings(self, cik, since):
            sic, out = super().filings(cik, since)
            return sic, out + [Filing("8-K", None, utc(12), "2.02"), Filing("10-Q", date(2026, 12, 31), utc(12, 30), "")]

    collect(conn, cfg, finnhub=Leaky, sec=LeakySec())
    a = answers(conn, cfg)
    assert (2026, 4) in a.results  # the leak is really in the data being read
    leaked = a.inputs()
    assert {k: v["value"] for k, v in leaked.items()} == {k: v["value"] for k, v in clean.items()}


def test_everything_is_missing_with_a_reason_when_nothing_was_collected(conn, cfg):
    clock = Clock(utc(20, 20))
    snapshot.run(conn, cfg, FakeFinnhub([report("AAA", eps=None, revenue=None)]), FakeAlpaca(clock), clock)
    inputs = answers(conn, cfg).inputs()
    present = {k for k, v in inputs.items() if v["value"] is not None}
    assert present == {"last_price", "previous_close", "average_dollar_volume", "implied_move"}
    assert all(v["missing_reason"] for k, v in inputs.items() if k not in present)


def test_the_locked_record_holds_the_answers(conn, cfg):
    collect(conn, cfg)
    predict.lock(conn, cfg, Clock(CUTOFF))
    saved = json.loads(conn.execute("SELECT inputs_json FROM predictions").fetchone()[0])
    assert saved == json.loads(json.dumps(answers(conn, cfg).inputs()))
    assert saved["past_up_share"]["n"] == 3 and predict.verify(conn) == []


def test_report_time_conflicts_are_missing_and_late_filings_use_the_calendar(conn, cfg):
    class Late(Sec):
        release = utc(15, 0, date(2026, 10, 16))  # filed during trading the next day

    class Conflict(Sec):
        release = utc(12, 0, date(2026, 10, 15))  # before the open; the calendar says after the close

    collect(conn, cfg, sec=Late())
    assert answers(conn, cfg).q7[0]["gap"] == pytest.approx(0.10)
    collect(conn, cfg, sec=Conflict())
    a = answers(conn, cfg)
    assert a.q7[0]["missing_reason"] == a.q2["gap"]["missing_reason"] == "sources_disagree_on_report_time"
    assert a.q7_summary["gap_count"] == 2


def test_growth_from_a_loss_is_missing(conn, cfg):
    class Loss(Finnhub):
        results = [QuarterResult(2025, 4, None, "unknown", None, -0.5, -0.4)] + Finnhub.results[2:]

    collect(conn, cfg, finnhub=Loss)
    q5 = answers(conn, cfg).q5
    assert q5["eps_expected_growth"]["missing_reason"] == "year_ago_not_positive"
    assert q5["eps_last_growth"]["missing_reason"] == "quarter_not_found"


def test_the_history_job_picks_stocks_that_report_soon_and_pass_the_filter(conn, cfg):
    rows = [report("AAA", date(2027, 1, 20)), report("FAR", date(2027, 3, 1))]
    yesterday = Clock(utc(20, 20, date(2027, 1, 13)))
    snapshot.run(conn, cfg, Finnhub(rows), Alpaca(yesterday), yesterday)
    clock = Clock(utc(17))
    assert history.run(conn, cfg, Finnhub(rows), Alpaca(clock), Sec(), clock)["detail"] == "companies: 1 of 1 refreshed"
    assert history.run(conn, cfg, Finnhub(rows), Alpaca(clock), Sec(), clock)["detail"] == "companies: 0 of 1 refreshed"


# --- the page ---

@pytest.fixture
def client(tmp_path):
    cfg = Config(db_path=str(tmp_path / "t.db"))
    conn = connect(cfg.db_path)
    collect(conn, cfg)
    conn.close()
    return TestClient(create_app(cfg, now=Clock(utc(20, 30))), base_url="http://localhost",
                      headers={"origin": "http://localhost"})


FORM = {"given_on": "2026-10-15", "metric": "revenue", "period": "q4 2026", "low": "130", "high": "134", "consensus": "120"}


def test_stock_page_shows_answers_and_marks_what_is_missing(client):
    page = client.get("/stock/AAA").text
    for text in ("+10.0%", "$132.00M", "27.5×", "no snapshot from that time", "Prediction locks 14 Jan 2027 21:45",
                 "&lt;b&gt;Old &amp; new&lt;/b&gt;"):
        assert text in page
    assert "javascript:" not in page and "None" not in page
    assert client.get("/stock/ZZZ").status_code == 200 and client.get("/").status_code == 200


def test_guidance_form(client):
    assert client.post("/stock/AAA/guidance", data=FORM).status_code == 200
    assert "$130.00M" in client.get("/stock/AAA").text
    assert client.post("/stock/AAA/guidance", data=FORM, headers={"origin": "https://evil.example"}).status_code == 403
    bad = client.post("/stock/AAA/guidance", data=FORM | {"low": "nan"})
    assert bad.status_code == 400 and "Low must be a number" in bad.text


def test_guidance_values_are_checked():
    assert read_guidance(FORM, DAY)["low"] == 130e6
    for change in ({"given_on": "2027-01-15"}, {"high": "1"}, {"metric": "x"}, {"period": " "}, {"low": ""}):
        with pytest.raises(ValueError):
            read_guidance(FORM | change, DAY)
