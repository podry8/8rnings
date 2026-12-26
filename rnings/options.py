"""Options-implied move: price of the at-the-money straddle / stock price,
on the first expiry that still trades on the reaction day."""
from dataclasses import dataclass
from datetime import date, datetime

from .sources import OptionQuote


@dataclass(frozen=True)
class ImpliedMove:
    has_options: bool
    missing_reason: str | None = None
    value: float | None = None
    expiry: date | None = None
    strike: float | None = None
    call: OptionQuote | None = None
    put: OptionQuote | None = None


def implied_move(chain: list[OptionQuote], spot: float, reaction: date, session_open: datetime) -> ImpliedMove:
    chain = [q for q in chain if q.expiry >= reaction]
    if not chain:
        return ImpliedMove(False, "no_listed_options")
    expiry = min(q.expiry for q in chain)
    calls = {q.strike: q for q in chain if q.expiry == expiry and q.kind == "C"}
    puts = {q.strike: q for q in chain if q.expiry == expiry and q.kind == "P"}
    strikes = calls.keys() & puts.keys()
    if not strikes:
        return ImpliedMove(True, "no_matching_call_and_put", expiry=expiry)
    strike = min(strikes, key=lambda k: (abs(k - spot), k))
    call, put = calls[strike], puts[strike]
    found = dict(expiry=expiry, strike=strike, call=call, put=put)
    if any(q.bid is None or q.ask is None or q.bid <= 0 or q.ask < q.bid for q in (call, put)):
        return ImpliedMove(True, "no_two_sided_quote", **found)
    if any(q.at is None or q.at < session_open for q in (call, put)):
        return ImpliedMove(True, "stale_quote", **found)
    straddle = (call.bid + call.ask) / 2 + (put.bid + put.ask) / 2
    return ImpliedMove(True, None, straddle / spot, **found)
