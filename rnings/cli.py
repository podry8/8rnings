import argparse
import logging

from . import config, predict, scheduler, snapshot
from .db import connect
from .sources import Alpaca, Finnhub


def main():
    p = argparse.ArgumentParser(prog="rnings")
    p.add_argument("command", choices=["snapshot", "lock", "run", "verify", "serve"],
                   help="snapshot: collect today's data; lock: save predictions; run: do both every trading day; "
                        "verify: check that locked predictions are untouched; serve: open the web page")
    command = p.parse_args().command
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
    if command == "snapshot":
        print(snapshot.run(conn, cfg, *sources))
    else:
        scheduler.run_forever(conn, cfg, *sources)
