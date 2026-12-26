from datetime import date

import pytest

from rnings.clock import Sessions, cutoff, prague, sessions_for, to_db
from rnings.gaps import close_to_close, is_up, opening_gap
from tests.conftest import utc

THU, FRI, TUE = date(2027, 1, 14), date(2027, 1, 15), date(2027, 1, 19)  # Mon 18 Jan is a holiday
OPEN_CLOSE = {date(2027, 1, 13): (90, 100), THU: (110, 105), FRI: (84, 126), TUE: (63, 63)}


def moves(report_date, timing):
    s = sessions_for(report_date, timing)
    entry_close = OPEN_CLOSE[s.entry][1]
    return opening_gap(entry_close, OPEN_CLOSE[s.reaction][0]), close_to_close(entry_close, OPEN_CLOSE[s.reaction][1])


def test_before_open_uses_the_previous_close_and_the_same_day_open():
    assert sessions_for(THU, "bmo") == Sessions(date(2027, 1, 13), THU)
    assert moves(THU, "bmo") == pytest.approx((0.10, 0.05))


def test_after_close_uses_the_same_day_close_and_the_next_open():
    assert sessions_for(THU, "amc") == Sessions(THU, FRI)
    assert moves(THU, "amc") == pytest.approx((-0.20, 0.20))


def test_weekends_and_holidays_are_skipped():
    assert sessions_for(FRI, "amc") == Sessions(FRI, TUE)
    assert sessions_for(TUE, "bmo") == Sessions(FRI, TUE)
    assert sessions_for(date(2027, 1, 16), "amc") == Sessions(FRI, TUE)


@pytest.mark.parametrize("timing", ["dmh", "unknown"])
def test_unclear_timing_has_no_gap(timing):
    assert sessions_for(THU, timing) is None


def test_missing_prices_stay_missing_and_zero_is_not_up():
    assert opening_gap(None, 100) is None and opening_gap(100, None) is None and is_up(None) is None
    assert is_up(0.0) is False and is_up(0.01) is True


def test_cutoff_follows_early_closes_and_daylight_saving():
    assert cutoff(date(2027, 1, 14)) == utc(20, 45)
    assert cutoff(date(2026, 7, 14)) == utc(19, 45, date(2026, 7, 14))
    assert cutoff(date(2026, 12, 24)) == utc(17, 45, date(2026, 12, 24))  # closes 13:00 New York


def test_times_are_shown_in_prague():
    assert prague(to_db(utc(20, 45))) == "14 Jan 2027 21:45"
    assert prague(to_db(utc(19, 45, date(2026, 7, 14)))) == "14 Jul 2026 21:45"
