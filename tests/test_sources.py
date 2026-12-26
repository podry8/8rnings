from datetime import date

import httpx
import pytest

from rnings.options import implied_move
from rnings.sources import Alpaca, Finnhub, OptionQuote, SourceError
from tests.conftest import NEXT, utc

OPEN = utc(14, 30)


def finnhub(handler):
    return Finnhub("secret", httpx.MockTransport(handler), sleep=lambda s: None)


def alpaca(handler):
    return Alpaca("id", "secret", httpx.MockTransport(handler), sleep=lambda s: None)


def test_finnhub_calendar_keeps_missing_values_and_hides_the_key():
    seen = []

    def reply(request):
        seen.append(request)
        base = {"date": "2027-01-14", "year": 2026, "quarter": 4}
        return httpx.Response(200, json={"earningsCalendar": [
            base | {"symbol": "AAA", "hour": "amc", "epsEstimate": 1.5, "revenueEstimate": 10, "epsActual": None},
            base | {"symbol": "BBB", "hour": "", "epsEstimate": None, "revenueEstimate": None, "epsActual": 0}]})

    a, b = finnhub(reply).calendar(date(2027, 1, 14), date(2027, 1, 20))
    assert (a.timing, a.eps_estimate, a.already_reported) == ("amc", 1.5, False)
    assert (b.timing, b.eps_estimate, b.revenue_estimate, b.already_reported) == ("unknown", None, None, True)
    assert "secret" not in str(seen[0].url)


def test_a_calendar_reply_that_may_be_cut_off_is_split():
    asked = []

    def reply(request):
        p = request.url.params
        asked.append((p["from"], p["to"]))
        n = 1500 if p["from"] != p["to"] else 1
        return httpx.Response(200, json={"earningsCalendar": [
            {"symbol": f"S{i}", "date": p["from"], "year": 2026, "quarter": 4} for i in range(n)]})

    assert len(finnhub(reply).calendar(date(2027, 1, 14), date(2027, 1, 15))) == 2
    assert asked == [("2027-01-14", "2027-01-15"), ("2027-01-14", "2027-01-14"), ("2027-01-15", "2027-01-15")]


def test_errors_are_retried_then_reported():
    calls = []

    def reply(request):
        calls.append(1)
        return httpx.Response(429)

    with pytest.raises(SourceError, match="HTTP 429"):
        finnhub(reply).calendar(NEXT, NEXT)
    assert len(calls) == 3


def test_alpaca_bars_follow_pages_and_use_the_new_york_date():
    def reply(request):
        second = "page_token" in request.url.params
        bar = {"t": "2027-01-13T05:00:00Z" if second else "2027-01-12T05:00:00Z", "o": 1, "h": 2, "l": 1, "c": 2, "v": 9}
        return httpx.Response(200, json={"bars": {"AAA": [bar]}, "next_page_token": None if second else "x"})

    assert [b.session for b in alpaca(reply).bars(["AAA"], date(2027, 1, 12), date(2027, 1, 13))] == [
        date(2027, 1, 12), date(2027, 1, 13)]


def test_option_symbols_are_read_correctly():
    def reply(request):
        quote = {"bp": 2.9, "ap": 3.1, "t": "2027-01-14T20:05:00.123456789Z"}
        return httpx.Response(200, json={"snapshots": {"AAA270115C00102500": {"latestQuote": quote}, "AAA270115P00102500": {}}})

    call, put = alpaca(reply).option_chain("AAA", NEXT, 100)
    assert (call.expiry, call.kind, call.strike, call.bid) == (NEXT, "C", 102.5, 2.9)
    assert put.bid is None


def q(kind, strike=100.0, bid=2.0, ask=3.0, expiry=NEXT, at=utc(20)):
    return OptionQuote(expiry, kind, strike, bid, ask, at)


def test_implied_move_uses_the_nearest_expiry_and_strike():
    later = date(2027, 1, 22)
    chain = [q("C"), q("P"), q("C", 105), q("P", 105), q("C", expiry=later, ask=9), q("P", expiry=later, ask=9)]
    m = implied_move(chain, 101, NEXT, OPEN)
    assert (m.strike, m.expiry) == (100, NEXT)
    assert m.value == pytest.approx(5 / 101)


@pytest.mark.parametrize("chain,reason", [
    ([], "no_listed_options"),
    ([q("C"), q("P", 105)], "no_matching_call_and_put"),
    ([q("C", bid=0), q("P")], "no_two_sided_quote"),
    ([q("C"), q("P", ask=None)], "no_two_sided_quote"),
    ([q("C"), q("P", at=utc(20, 0, date(2027, 1, 13)))], "stale_quote"),
    ([q("C", expiry=date(2027, 1, 14)), q("P", expiry=date(2027, 1, 14))], "no_listed_options"),
])
def test_unusable_option_quotes_are_missing(chain, reason):
    m = implied_move(chain, 100, NEXT, OPEN)
    assert m.value is None and m.missing_reason == reason
