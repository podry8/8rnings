"""Pure calculations on SEC filings: report times, quarterly revenue,
trailing 12-month EPS and a sector fund for comparison."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .clock import NEW_YORK, is_session, session_close, session_open
from .sources import REVENUE_CONCEPTS, Filing


def timing_of(moment: datetime) -> tuple[date, str]:
    """(New York date, bmo/amc/dmh) of the moment a release became public."""
    day = moment.astimezone(NEW_YORK).date()
    if not is_session(day) or moment < session_open(day):
        return day, "bmo"
    return day, "amc" if moment >= session_close(day) else "dmh"


@dataclass(frozen=True)
class Release:
    period_end: date
    accepted: datetime


def releases(filings: list[Filing], known_dates: list[date]) -> list[Release]:
    """The earnings release of each quarter, newest first. Companies can file
    several results notices in a quarter (early warnings, monthly sales): take the one
    next to a known report date, else the last one before the full quarterly report."""
    notices = [f for f in filings if f.form == "8-K"]
    out = {}
    for full in filings:
        if full.form == "8-K" or full.period_end is None:
            continue
        ours = sorted(f.accepted for f in notices
                      if full.period_end < f.accepted.date() and f.accepted <= full.accepted + timedelta(days=1))
        # A notice older than 120 days belongs to another quarter.
        ours = [a for a in ours if (full.accepted - a).days <= 120]
        if ours:
            near = [a for a in ours if any(abs((a.date() - d).days) <= 4 for d in known_dates)]
            out[full.period_end] = Release(full.period_end, (near or ours)[-1])
    return sorted(out.values(), key=lambda r: r.accepted, reverse=True)


def _days(f: dict) -> int:
    return (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days + 1


@dataclass(frozen=True)
class QuarterRevenue:
    period_end: date
    value: float
    concept: str
    derived: bool  # fourth quarter = full year minus nine months
    filed: date


def quarterly_revenue(facts: dict) -> list[QuarterRevenue]:
    """Revenue per quarter as first filed, all from one line of the accounts."""
    best: list[QuarterRevenue] = []
    for concept in REVENUE_CONCEPTS:
        first = {}
        for f in sorted(facts.get(concept, []), key=lambda f: f["filed"]):
            first.setdefault((f["start"], f["end"]), f)
        out = {}
        for (start, end), f in first.items():
            if 75 <= _days(f) <= 105:
                out[end] = QuarterRevenue(date.fromisoformat(end), f["val"], concept, False, date.fromisoformat(f["filed"]))
        for (start, end), year in first.items():
            nine = next((f for (s, _), f in first.items() if s == start and 255 <= _days(f) <= 290), None)
            if 350 <= _days(year) <= 380 and nine and end not in out:
                out[end] = QuarterRevenue(date.fromisoformat(end), year["val"] - nine["val"], concept, True,
                                          date.fromisoformat(year["filed"]))
        rows = sorted(out.values(), key=lambda q: q.period_end)
        if rows and (not best or (rows[-1].period_end, len(rows)) > (best[-1].period_end, len(best))):
            best = rows
    return best


def trailing_eps(eps_facts: list[dict], on: date, split_factor) -> float | None:
    """Diluted EPS of the last four quarters filed before `on`, on today's share
    basis. split_factor(filed) turns a per-share figure from that day into today's."""
    known = {}
    for f in sorted(eps_facts, key=lambda f: f["filed"]):
        if f["filed"] < on.isoformat():
            known[f["start"], f["end"]] = f
    if not known:
        return None

    def value(f):
        factor = split_factor(date.fromisoformat(f["filed"]))
        return None if factor is None else f["val"] * factor

    end = max(e for _, e in known)
    if (on - date.fromisoformat(end)).days > 200:
        return None  # too old to describe the company on that day
    ending = [f for (_, e), f in known.items() if e == end]
    full = next((f for f in ending if 350 <= _days(f) <= 380), None)
    if full:
        return value(full)
    ytd = max((f for f in ending if _days(f) < 300), key=_days, default=None)
    if ytd is None:
        return None
    start = date.fromisoformat(ytd["start"])

    def near(text, target):
        return abs((date.fromisoformat(text) - target).days) <= 10

    year = next((f for f in known.values() if 350 <= _days(f) <= 380 and near(f["end"], start - timedelta(days=1))), None)
    before = next((f for f in known.values() if near(f["start"], start - timedelta(days=364))
                   and near(f["end"], date.fromisoformat(end) - timedelta(days=364))), None)
    parts = [value(f) if f else None for f in (ytd, year, before)]
    return None if None in parts else parts[0] + parts[1] - parts[2]


# First match wins. SIC codes are coarse, so the page always shows the fund used.
SECTORS = [
    ("XLE", [(1200, 1399), (2900, 2999), (3533, 3533), (4600, 4699), (4922, 4922), (5171, 5172)]),
    ("XLV", [(2833, 2836), (3841, 3851), (5047, 5047), (5122, 5122), (5912, 5912), (6324, 6324), (8000, 8099), (8731, 8731)]),
    ("XLK", [(3570, 3579), (3559, 3559), (3661, 3679), (3820, 3829), (7370, 7379)]),
    ("XLY", [(1531, 1531), (2200, 2399), (2500, 2599), (3000, 3021), (3100, 3199), (3630, 3659), (3711, 3719), (3751, 3751),
             (3900, 3999), (4700, 4700), (5200, 5330), (5500, 5899), (5900, 5999), (7000, 7099), (7990, 7999), (8200, 8299)]),
    ("XLP", [(100, 999), (2000, 2199), (2840, 2844), (5140, 5159), (5180, 5189), (5331, 5499)]),
    ("XLC", [(2700, 2799), (4800, 4899), (7310, 7319), (7800, 7989)]),
    ("XLRE", [(6500, 6599), (6798, 6798)]),
    ("XLF", [(6000, 6499), (6700, 6769), (6771, 6797), (6799, 6799)]),
    ("XLU", [(4900, 4952), (4960, 4999)]),
    ("XLB", [(1000, 1099), (1400, 1499), (2400, 2499), (2600, 2699), (2800, 2899), (3200, 3399)]),
    ("XLI", [(1500, 1799), (3400, 3599), (3600, 3799), (3812, 3812), (4000, 4799), (4953, 4959), (5000, 5199), (7500, 7699)]),
]
SECTOR_FUNDS = [name for name, _ in SECTORS]


def sector_fund(sic: str | None) -> str | None:
    if not sic or not sic.isdigit():
        return None
    return next((name for name, ranges in SECTORS if any(a <= int(sic) <= b for a, b in ranges)), None)
