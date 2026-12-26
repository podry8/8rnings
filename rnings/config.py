import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    db_path: str = "data/8rnings.db"
    finnhub_key: str = ""
    alpaca_key_id: str = ""
    alpaca_secret: str = ""
    sec_contact: str = ""  # optional, sent to SEC only
    # Liquidity filter
    min_price: float = 5.0
    min_dollar_volume: float = 20_000_000.0
    volume_sessions: int = 20
    # How far ahead each kind of snapshot looks, in calendar days
    calendar_days: int = 100
    options_days: int = 14
    price_days: int = 130  # daily prices kept current, enough to reach the last report
    history_max_age_days: int = 7
    # Minutes before the close of the entry session
    history_lead_min: int = 240
    snapshot_lead_min: int = 40
    cutoff_lead_min: int = 15
    # Stock Finder
    finder_cache: str = "data/finder_cache.db"
    finder_min_mcap: float = 1e9
    finder_min_turnover: float = 20e6
    finder_cost_bps: float = 10.0  # per side, of the amount traded


def load() -> Config:
    load_dotenv()
    env = os.environ
    return Config(
        db_path=env.get("RNINGS_DB", Config.db_path),
        finnhub_key=env.get("FINNHUB_API_KEY", ""),
        alpaca_key_id=env.get("ALPACA_KEY_ID", ""),
        alpaca_secret=env.get("ALPACA_SECRET_KEY", ""),
        sec_contact=env.get("SEC_CONTACT", ""),
        finder_cache=env.get("FINDER_CACHE", Config.finder_cache),
        finder_min_mcap=float(env.get("FINDER_MIN_MCAP") or Config.finder_min_mcap),
        finder_min_turnover=float(env.get("FINDER_MIN_TURNOVER") or Config.finder_min_turnover),
        finder_cost_bps=float(env.get("FINDER_COST_BPS") or Config.finder_cost_bps),
    )
