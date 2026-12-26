"""Time and trading sessions. Stored times are fixed-width UTC strings, so
comparing them as text in SQL is the same as comparing them as times."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars
import pandas as pd

UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")
PRAGUE = ZoneInfo("Europe/Prague")


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_db(t: datetime) -> str:
    if t.tzinfo is None:
        raise ValueError("naive datetime: times must carry a time zone")
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def from_db(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def prague(s: str | None) -> str:
    return from_db(s).astimezone(PRAGUE).strftime("%d %b %Y %H:%M") if s else "missing"


@lru_cache(maxsize=1)
def _calendar():
    # Explicit bounds: the library otherwise stops one year ahead of today.
    end = pd.Timestamp(date.today() + timedelta(days=360))
    return exchange_calendars.get_calendar("XNYS", start="2015-01-01", end=end)


def is_session(d: date) -> bool:
    return _calendar().is_session(pd.Timestamp(d))


def session_on_or_after(d: date) -> date:
    return _calendar().date_to_session(pd.Timestamp(d), direction="next").date()


def previous_session(session: date) -> date:
    return _calendar().previous_session(pd.Timestamp(session)).date()


def session_after(session: date, count: int) -> date:
    """The trading day `count` sessions after this one."""
    return _calendar().session_offset(pd.Timestamp(session), count).date()


def session_open(session: date) -> datetime:
    return _calendar().session_open(pd.Timestamp(session)).to_pydatetime().astimezone(UTC)


def session_close(session: date) -> datetime:
    """Real close, including early closes such as Christmas Eve."""
    return _calendar().session_close(pd.Timestamp(session)).to_pydatetime().astimezone(UTC)


def cutoff(entry_session: date, lead_min: int = 15) -> datetime:
    return session_close(entry_session) - timedelta(minutes=lead_min)


@dataclass(frozen=True)
class Sessions:
    entry: date     # last session that closes before the report
    reaction: date  # first session that opens after the report


def sessions_for(report_date: date, timing: str) -> Sessions | None:
    """bmo = before market open, amc = after market close. Any other timing
    has no well-defined opening gap, so the answer is None, never a guess."""
    if timing == "bmo":
        reaction = session_on_or_after(report_date)
    elif timing == "amc":
        reaction = session_on_or_after(report_date + timedelta(days=1))
    else:
        return None
    return Sessions(previous_session(reaction), reaction)
