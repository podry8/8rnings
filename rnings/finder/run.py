"""`rnings finder <step>`: update, backtest, predict, score, or all of them."""
import json
import logging
import time
from contextlib import contextmanager

from threadpoolctl import threadpool_limits

from ..config import Config
from ..db import connect
from ..sources import Finnhub, Sec
from . import cache, fetch, live, model, signals
from .signals import Market

log = logging.getLogger("rnings")
STEPS = ("update", "score", "backtest", "predict")


def main(cfg: Config, step: str) -> None:
    if step not in STEPS + ("all",):
        raise SystemExit(f"Unknown finder step '{step}'. Use one of: {', '.join(STEPS)}, all.")
    store, conn = cache.connect(cfg.finder_cache), connect(cfg.db_path)
    try:
        for name in STEPS if step == "all" else (step,):
            log.info("finder: %s", name)
            with threadpool_limits(1):  # these small fits are ten times slower when threads compete
                globals()[name](store, conn, cfg)
    finally:
        store.close()
        conn.close()


def update(store, conn, cfg) -> None:
    result = fetch.update(store, conn, cfg, Sec(cfg.sec_contact), Finnhub(cfg.finnhub_key) if cfg.finnhub_key else None)
    errors = result.pop("errors")
    log.info("downloaded: %s, %d problems", result, len(errors))
    for e in errors[:20]:
        log.info("  %s", e)


def backtest(store, conn, cfg) -> None:
    with timed("reading the cache"):
        market = Market(store, cfg)
    last = len(market.sessions) - 1
    days = model.sample_days(len(market.sessions))
    with timed("main test"):
        result, df = model.evaluate(market, model.panel(market, days))
    result["other_starts"] = []
    for start in (5, 10, 15):
        r, _ = model.evaluate(market, model.panel(market, model.sample_days(len(market.sessions), start)))
        result["other_starts"].append({"start": start, "gain_t": r["model"]["gain_t"], "rank_t": r["model"]["rank_t"],
                                       "log_loss": r["model"]["log_loss"], "base_log_loss": r["model"]["base_log_loss"],
                                       "top_vs_all_net": r["portfolios"]["model_top_vs_all"]["net"],
                                       "top_vs_all_t": r["portfolios"]["model_top_vs_all"]["t_net"], "edge": r["edge"]})
    result["coverage"] = coverage(store, market, df)
    trained = model.final(df, last)
    number = live.save_model(conn, market.sessions[last].date(), trained, result)
    log.info("model %d saved", number)
    m, top = result["model"], result["portfolios"]["model_top_vs_all"]
    log.info("%s: log loss %.4f against %.4f for the base rate (t %.1f); top tenth minus all stocks %+.2f%% per 20 days "
             "after costs (t %.1f)", "EDGE" if result["edge"] else "NO PROVEN EDGE", m["log_loss"], m["base_log_loss"],
             m["gain_t"] or 0, top["net"] * 100, top["t_net"] or 0)


@contextmanager
def timed(what):
    began = time.monotonic()
    yield
    log.info("%s took %.0f s", what, time.monotonic() - began)


def coverage(store, market, df) -> dict:
    """What the test could not see."""
    sec = Sec()
    today = {c for r in store.execute("SELECT ciks_json FROM ciks WHERE period >= 'CY2025'") for c in json.loads(r["ciks_json"])}
    tested = {r["cik"] for r in store.execute("SELECT cik FROM companies WHERE ticker IS NOT NULL")}
    gone = []
    for year in range(2016, market.sessions[-1].year):
        then = fetch.frame(store, sec, "us-gaap/Assets/USD", f"CY{year}Q4I")
        if then:
            gone.append({"year": year, "companies": len(then), "gone": len(then - today),
                         "without_ticker": len(then - tested)})
    now = df[df["i"] == df["i"].max()]
    return {"gone": gone, "signal_present": {n: float(df[n].notna().mean()) for n in signals.NAMES},
            "stocks_per_day": {str(market.sessions[i].date()): int(n) for i, n in df.groupby("i").size().iloc[::13].items()},
            "newest_day_stocks": len(now),
            "unknown_size": market.unknown_size(len(market.sessions) - 1)}


def predict(store, conn, cfg) -> None:
    log.info("logged: %s", live.log_today(conn, Market(store, cfg)))


def score(store, conn, cfg) -> None:
    log.info("scored: %s", live.score_due(conn, store))
