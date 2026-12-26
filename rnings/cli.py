import argparse
import logging

from . import config, history, predict, scheduler, snapshot
from .db import connect
from .sources import Alpaca, Finnhub, Sec


def main():
    p = argparse.ArgumentParser(prog="rnings")
    p.add_argument("command", choices=["snapshot", "history", "lock", "run", "verify", "serve"],
                   help="snapshot: collect today's data; history: look up the past of stocks that report soon; lock: save predictions; run: do all of it every trading day; "
                        "verify: check that locked predictions are untouched; serve: open the web page")
    p.add_argument("ticker", nargs="?", help="history only: look up this one stock")
    args = p.parse_args()
    command = args.command
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = config.load()
    if command == "serve":
        import uvicorn

        from .web import create_app
        return uvicorn.run(create_app(cfg), host="127.0.0.1", port=8000)
    conn = connect(cfg.db_path)
    if command == "lock":
        return print(predict.lock(conn, cfg))
    if command == "verify":
        bad = predict.verify(conn)
        if bad:
            raise SystemExit(f"Altered predictions: {bad}")
        return print("All locked predictions are untouched.")
    if not (cfg.finnhub_key and cfg.alpaca_key_id and cfg.alpaca_secret):
        raise SystemExit("Missing API keys. Copy .env.example to .env and fill it in.")
    sources = Finnhub(cfg.finnhub_key), Alpaca(cfg.alpaca_key_id, cfg.alpaca_secret)
    sec = Sec(cfg.sec_contact)
    if command == "snapshot":
        print(snapshot.run(conn, cfg, *sources))
    elif command == "history":
        print(history.run(conn, cfg, *sources, sec, only=args.ticker and args.ticker.upper()))
    else:
        scheduler.run_forever(conn, cfg, *sources, sec)
