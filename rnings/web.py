import json
from datetime import date
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.templating import Jinja2Templates

from . import asof, config, predict
from .clock import NEW_YORK, prague, sessions_for, utcnow
from .db import connect

templates = Jinja2Templates(Path(__file__).parent / "templates")
templates.env.filters["prague"] = prague
templates.env.filters["words"] = lambda s: s.replace("_", " ")


def create_app(cfg: config.Config | None = None, banner: str | None = None) -> FastAPI:
    cfg = cfg or config.load()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/")
    def status(request: Request):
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
            upcoming, today = [], utcnow().astimezone(NEW_YORK).date().isoformat()
            for r in asof.latest_calendar(conn, utcnow()):
                s = sessions_for(date.fromisoformat(r["report_date"]), r["timing"])
                if r["report_date"] >= today and not r["already_reported"]:
                    upcoming.append(dict(r) | {"entry": s and s.entry})
            upcoming.sort(key=lambda r: (r["report_date"], r["ticker"]))
            return templates.TemplateResponse(request, "status.html", {
                "jobs": jobs, "predictions": predictions, "skips": skips, "upcoming": upcoming[:100],
                "upcoming_total": len(upcoming), "broken": predict.verify(conn), "banner": banner})
        finally:
            conn.close()

    return app
