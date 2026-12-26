from datetime import date, datetime, timedelta

import pytest

from rnings.clock import UTC, previous_session
from rnings.config import Config
from rnings.db import connect
from rnings.sources import Bar, CalendarRow, OptionQuote, SourceError

# Thursday 14 Jan 2027. New York is UTC-5, so the close is 21:00 UTC and the cutoff 20:45 UTC.
DAY = date(2027, 1, 14)
NEXT = date(2027, 1, 15)


def utc(hour, minute=0, day=DAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


class Clock:
    """Moves on by a millisecond per call, like a real clock."""

    def __init__(self, t):
        self.t = t

    def __call__(self):
        self.t += timedelta(milliseconds=1)
        return self.t


def report(ticker, day=DAY, timing="amc", eps=1.5, revenue=2e9, reported=False):
    return CalendarRow(ticker, 2026, 4, day, timing, eps, revenue, reported)


class FakeFinnhub:
    def __init__(self, rows):
        self.rows = rows

    def calendar(self, start, end):
        return [r for r in self.rows if start <= r.report_date <= end]


class FakeAlpaca:
    def __init__(self, clock, price=100.0, volume=1e6, no_options=(), no_bars=()):
        self.clock, self.price, self.volume = clock, price, volume
        self.no_options, self.no_bars = no_options, no_bars

    def bars(self, tickers, start, end):
        out, day = [], end
        while day >= start:
            out += [Bar(t, day, self.price, self.price, self.price, self.price, self.volume)
                    for t in tickers if t not in self.no_bars]
            day = previous_session(day)
        return out

    def last_trades(self, tickers):
        return {t: (self.price, self.clock.t - timedelta(minutes=15)) for t in tickers}

    def option_chain(self, ticker, first_expiry, spot):
        if ticker in self.no_options:
            return []
        at = self.clock.t - timedelta(minutes=15)
        return [OptionQuote(first_expiry, k, spot, 2.9, 3.1, at) for k in "CP"]


class Broken:
    def __getattr__(self, name):
        def fail(*a):
            raise SourceError("HTTP 503")
        return fail


@pytest.fixture
def cfg():
    return Config()


@pytest.fixture
def conn():
    c = connect(":memory:")
    yield c
    c.close()
