from datetime import date, datetime

import pytest

from rnings.clock import NEW_YORK, UTC
from rnings.fundamentals import quarterly_revenue, releases, sector_fund, timing_of, trailing_eps
from rnings.sources import Filing


def ny(y, m, d, hour, minute=0):
    return datetime(y, m, d, hour, minute, tzinfo=NEW_YORK).astimezone(UTC)


@pytest.mark.parametrize("moment,expected", [
    (ny(2026, 7, 30, 16, 30), "amc"), (ny(2026, 7, 30, 16, 0), "amc"), (ny(2026, 7, 30, 6, 45), "bmo"),
    (ny(2026, 7, 30, 11), "dmh"), (ny(2026, 12, 24, 13, 30), "amc"), (ny(2026, 7, 25, 11), "bmo")])
def test_report_time_comes_from_the_filing_time(moment, expected):
    assert timing_of(moment) == (moment.astimezone(NEW_YORK).date(), expected)


def test_the_earnings_release_is_told_apart_from_other_notices():
    q = date(2026, 9, 30)
    warning, release, monthly = ny(2026, 10, 5, 8), ny(2026, 10, 22, 16, 5), ny(2026, 11, 2, 8)
    filings = [Filing("8-K", None, t, "2.02") for t in (warning, release, monthly)]
    filings.append(Filing("10-Q", q, ny(2026, 11, 4, 17), ""))
    assert releases(filings, [date(2026, 10, 22)])[0].accepted == release
    assert releases(filings[:2] + filings[3:], [])[0].accepted == release


def fact(start, end, val, filed):
    return {"start": start, "end": end, "val": val, "filed": filed}


Q1, H1, NINE, FULL = (fact("2025-01-01", e, v, f) for e, v, f in [
    ("2025-03-31", 1.0, "2025-05-01"), ("2025-06-30", 2.2, "2025-08-01"), ("2025-09-30", 3.6, "2025-11-01"),
    ("2025-12-31", 5.0, "2026-02-10")])
NEXT_Q1 = fact("2026-01-01", "2026-03-31", 1.5, "2026-05-01")


def test_fourth_quarter_revenue_is_the_year_minus_nine_months():
    rows = quarterly_revenue({"Revenues": [Q1, H1, NINE, FULL, NEXT_Q1]})
    assert [(str(r.period_end), pytest.approx(r.value), r.derived) for r in rows] == [
        ("2025-03-31", 1.0, False), ("2025-12-31", 1.4, True), ("2026-03-31", 1.5, False)]


def test_trailing_eps_uses_only_what_was_filed_before_that_day():
    facts = [Q1, H1, NINE, FULL, NEXT_Q1]
    assert trailing_eps(facts, date(2026, 5, 1), lambda d: 1.0) == 5.0  # filed that day: not yet known
    assert trailing_eps(facts, date(2026, 5, 2), lambda d: 1.0) == pytest.approx(5.5)
    assert trailing_eps(facts, date(2025, 8, 2), lambda d: 1.0) is None  # no full year yet
    assert trailing_eps(facts, date(2027, 1, 14), lambda d: 1.0) is None  # out of date


def test_trailing_eps_is_put_on_todays_share_basis():
    # A 2-for-1 split between the annual and the next quarterly report
    halved = [Q1, FULL, fact("2026-01-01", "2026-03-31", 0.75, "2026-05-01")]
    assert trailing_eps(halved, date(2026, 5, 2), lambda d: 0.5 if d < date(2026, 4, 1) else 1.0) == pytest.approx(2.75)
    assert trailing_eps(halved, date(2026, 5, 2), lambda d: None) is None


def test_sector_funds():
    assert [sector_fund(s) for s in ("3571", "6021", "5331", "2834", "1311", None, "9999")] == [
        "XLK", "XLF", "XLP", "XLV", "XLE", None, None]
