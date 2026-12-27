import json
import math
import re
from datetime import date
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import asof, config, predict
from .clock import (NEW_YORK, cutoff, from_db, is_session, prague, previous_session, session_on_or_after, session_open,
                    sessions_for, to_db, utcnow)
from .db import add_fetch, connect, insert, transaction
from .finder import live
from .questions import Answers
from .sources import MANUAL

TICKER = re.compile(r"[A-Z][A-Z0-9.\-]{0,9}")


def show(v: float | None, kind: str) -> str:
    if v is None:
        return "missing"
    if kind == "money":
        for size, unit in ((1e9, "B"), (1e6, "M")):
            if abs(v) >= size:
                return f"${v / size:,.2f}{unit}"
        return f"${v:,.0f}"
    return {"pct": f"{v:+.1%}", "points": f"{v * 100:+.1f} pts", "share": f"{v:.0%}", "plusminus": f"±{v:.1%}",
            "times": f"{v:.1f}×", "eps": f"${v:.2f}" if v >= 0 else f"-${-v:.2f}"}[kind]


templates = Jinja2Templates(Path(__file__).parent / "templates")
templates.env.filters |= {"prague": prague, "words": lambda s: (s or "").replace("_", " "), "show": show}


def _data_session(conn, now) -> date:
    """The trading day the newest prices belong to, so weekends show the last snapshot."""
    row = conn.execute("SELECT MAX(session) FROM job_runs WHERE job IN ('snapshot', 'history')").fetchone()
    if row[0]:
        return date.fromisoformat(row[0])
    today = now.astimezone(NEW_YORK).date()
    return today if is_session(today) and now >= session_open(today) else previous_session(session_on_or_after(today))


def read_guidance(form: dict, today: date) -> dict:
    """Checked form values; raises ValueError with a message for the page."""
    def number(name, required=True):
        text = form.get(name, "").strip().replace(",", ".")
        if not text and not required:
            return None
        try:
            v = float(text)
        except ValueError:
            v = math.nan
        if not math.isfinite(v):
            raise ValueError(f"{name.capitalize()} must be a number.")
        return v

    try:
        given = date.fromisoformat(form.get("given_on", ""))
    except ValueError:
        raise ValueError("Enter the day the guidance was given.") from None
    if given > today:
        raise ValueError("Guidance cannot be dated in the future.")
    metric, period = form.get("metric"), " ".join(form.get("period", "").upper().split())
    if metric not in ("eps", "revenue") or not 0 < len(period) <= 20:
        raise ValueError("Choose a figure and enter its period.")
    low, high, consensus = number("low"), number("high"), number("consensus", required=False)
    if high < low:
        raise ValueError("High must not be below low.")
    scale = 1e6 if metric == "revenue" else 1
    return dict(given_on=given.isoformat(), metric=metric, period=period, low=low * scale, high=high * scale,
                consensus=None if consensus is None else consensus * scale)


def create_app(cfg: config.Config | None = None, banner: str | None = None, now=utcnow) -> FastAPI:
    cfg = cfg or config.load()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def same_site_only(request: Request, call_next):
        # The page has no login, so other websites must not be able to submit its forms.
        origin = request.headers.get("origin")
        if request.method == "POST" and (origin is None or urlsplit(origin).netloc != request.headers.get("host")):
            return PlainTextResponse("Refused: this form was sent from another site.", 403)
        return await call_next(request)

    @app.get("/")
    def status(request: Request, error: str | None = None):
        conn = connect(cfg.db_path)
        try:
            jobs = conn.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT 8").fetchall()
            predictions = []
            for p in conn.execute("""SELECT p.*, e.ticker, m.name model FROM predictions p
                    JOIN earnings_events e ON e.id = p.event_id JOIN model_versions m ON m.id = p.model_version_id
                    ORDER BY p.id DESC LIMIT 100"""):
                inputs = json.loads(p["inputs_json"])
                have = sum(i["value"] is not None for i in inputs.values())
                predictions.append(dict(p) | {"inputs": inputs, "have": have})
            skips = conn.execute("""SELECT s.*, e.ticker FROM prediction_skips s
                JOIN earnings_events e ON e.id = s.event_id ORDER BY s.id DESC LIMIT 100""").fetchall()
            upcoming, moment = [], now()
            today = moment.astimezone(NEW_YORK).date().isoformat()
            for r in asof.latest_calendar(conn, moment):
                s = sessions_for(date.fromisoformat(r["report_date"]), r["timing"])
                if r["report_date"] >= today and not r["already_reported"]:
                    upcoming.append(dict(r) | {"entry": s and s.entry})
            upcoming.sort(key=lambda r: (r["report_date"], r["ticker"]))
            return templates.TemplateResponse(request, "status.html", {
                "jobs": jobs, "predictions": predictions, "skips": skips, "upcoming": upcoming[:100],
                "upcoming_total": len(upcoming), "broken": predict.verify(conn), "banner": banner,
                "error": "Enter a stock symbol such as AAPL." if error else None})
        finally:
            conn.close()

    @app.get("/finder")
    def finder(request: Request):
        conn = connect(cfg.db_path)
        try:
            return templates.TemplateResponse(request, "finder.html", {"p": live.page(conn, now), "banner": banner})
        finally:
            conn.close()

    @app.get("/stock")
    def find(ticker: str = ""):
        ticker = ticker.strip().upper()
        return RedirectResponse(f"/stock/{ticker}" if TICKER.fullmatch(ticker) else "/?error=ticker", 303)

    def stock_page(request: Request, ticker: str, error: str | None = None, code: int = 200):
        conn = connect(cfg.db_path)
        try:
            at = moment = now()
            locked = conn.execute("""SELECT p.* FROM predictions p JOIN earnings_events e ON e.id = p.event_id
                WHERE e.ticker = ? ORDER BY p.id DESC LIMIT 1""", [ticker]).fetchone()
            row = asof.next_report(conn, ticker, at)
            if locked and row and row["event_id"] != locked["event_id"]:
                locked = None  # that prediction was for an earlier report
            if locked:
                # Show exactly what the prediction saw.
                at, session = from_db(locked["cutoff_at"]), date.fromisoformat(locked["entry_session"])
                row = next(r for r in asof.latest_calendar(conn, at, ticker) if r["event_id"] == locked["event_id"])
            else:
                session = _data_session(conn, at)
            context = {"ticker": ticker, "banner": banner, "error": error, "a": None,
                       "guidance": asof.guidance(conn, ticker, moment)}
            if row:
                answers = Answers(conn, cfg, row, at, session)
                inputs = json.loads(locked["inputs_json"]) if locked else answers.inputs()
                probability, known = predict.up_share(conn, at)
                if locked:
                    probability, known = locked["probability"], locked["known_results"]
                s = sessions_for(date.fromisoformat(row["report_date"]), row["timing"])
                context |= {"a": answers, "locked": locked, "probability": probability, "known": known,
                            "experimental": known < predict.MIN_RESULTS,
                            "locks_at": to_db(cutoff(s.entry, cfg.cutoff_lead_min)) if s else None,
                            "have": sum(i["value"] is not None for i in inputs.values()), "total": len(inputs)}
            return templates.TemplateResponse(request, "stock.html", context, status_code=code)
        finally:
            conn.close()

    @app.get("/stock/{ticker}")
    def stock(request: Request, ticker: str):
        if not TICKER.fullmatch(ticker):
            return RedirectResponse("/?error=ticker", 303)
        return stock_page(request, ticker)

    @app.post("/stock/{ticker}/guidance")
    async def save_guidance(request: Request, ticker: str):
        if not TICKER.fullmatch(ticker):
            return RedirectResponse("/?error=ticker", 303)
        body = await request.body()
        form = {k: v[0] for k, v in parse_qs(body[:4000].decode("utf-8", "replace")).items()}
        moment = now()
        try:
            entry = read_guidance(form, moment.astimezone(NEW_YORK).date())
        except ValueError as e:
            return stock_page(request, ticker, str(e), 400)
        conn = connect(cfg.db_path)
        try:
            with transaction(conn):
                insert(conn, "guidance", ticker=ticker, **entry,
                       fetch_id=add_fetch(conn, MANUAL, f"guidance {ticker}", moment))
        finally:
            conn.close()
        return RedirectResponse(f"/stock/{ticker}", 303)

    return app
