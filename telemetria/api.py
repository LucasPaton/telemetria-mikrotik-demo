"""API e painel em tempo real (SSE).

Executar: uvicorn telemetria.api:create_app --factory --port 8000
"""

import asyncio
import json
import os
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, StreamingResponse

from telemetria import db

STATIC = Path(__file__).parent / "static"


def status_of(sample: dict, now: float, stale_after: float) -> str:
    if now - sample["ts"] > stale_after:
        return "stale"  # o coletor parou de mandar notícias deste roteador
    return "online" if sample["online"] else "offline"


def create_app(database_url: str | None = None) -> FastAPI:
    engine = db.connect(database_url or os.environ.get("DATABASE_URL", "sqlite:///telemetria.db"))
    stale_after = float(os.environ.get("STALE_AFTER", "60"))
    push_every = float(os.environ.get("SSE_INTERVAL", "2"))
    app = FastAPI(title="Telemetria MikroTik")

    def fleet() -> list[dict]:
        now = time.time()
        return [{**s, "status": status_of(s, now, stale_after)} for s in db.latest(engine)]

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/routers")
    def routers():
        return fleet()

    @app.get("/api/routers/{name}/history")
    def history(name: str, minutes: float = 15):
        return db.history(engine, name, time.time() - minutes * 60)

    @app.get("/api/stream")
    async def stream(request: Request):
        async def events():
            while not await request.is_disconnected():
                data = await asyncio.to_thread(fleet)
                yield f"data: {json.dumps(data)}\n\n"
                await asyncio.sleep(push_every)

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return StreamingResponse(events(), media_type="text/event-stream", headers=headers)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    return app
