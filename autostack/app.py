"""HTTP API + UI."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import secrets
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import config
from .immich import ImmichError
from .service import Service

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
STATIC = Path(__file__).parent / "static"
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

service: Service


@asynccontextmanager
async def lifespan(app: FastAPI):
    global service
    Service.check_data_dir()
    service = Service()
    task = asyncio.create_task(service.scheduler_loop())
    yield
    task.cancel()
    await service.client.close()


app = FastAPI(title="Immich Auto Stacker", lifespan=lifespan)


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    if config.UI_PASSWORD:
        ok = False
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                user, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(user, config.UI_USERNAME or user) and secrets.compare_digest(pw, config.UI_PASSWORD)
            except ValueError:
                ok = False
        if not ok:
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Immich Auto Stacker"'})
    return await call_next(request)


def _conflict(e: Exception) -> HTTPException:
    return HTTPException(status_code=409, detail=str(e))


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
async def health():
    """Liveness only: doesn't contact Immich."""
    return {"ok": True}


@app.get("/api/status")
async def status():
    s = service.settings
    plan = service.plan
    return {
        "status": service.status,
        "busy": service.busy,
        "connection": await service.connection(),
        "immich_url": config.IMMICH_EXTERNAL_URL.rstrip("/"),
        "plan_id": plan.id if plan else None,
        "plan_stale": bool(plan and plan.settings != asdict(s)),
        "schedule": {
            "enabled": s.schedule_enabled,
            "mode": s.schedule_mode,
            "interval_minutes": s.schedule_interval_minutes,
            "next_run": service.next_run.isoformat() if service.next_run else None,
            "last_run": service.last_scheduled_run,
        },
        "last_job": service.history[0] if service.history else None,
    }


@app.post("/api/connection/test")
async def test_connection():
    return await service.connection(force=True)


@app.get("/api/plan")
async def get_plan():
    return service.plan.to_dict() if service.plan else None


@app.post("/api/scan", status_code=202)
async def scan(body: dict = Body(default={})):
    lookback = body.get("lookback_days")
    try:
        lookback = None if lookback in (None, "") else max(0, int(lookback))
        service.start_job(trigger="manual", scan=True, execute=False, lookback_days=lookback)
    except ValueError:
        raise HTTPException(400, "lookback_days must be a number")
    except RuntimeError as e:
        raise _conflict(e)
    return {"started": True}


@app.post("/api/execute", status_code=202)
async def execute(body: dict = Body(...)):
    if not service.plan or body.get("plan_id") != service.plan.id:
        raise HTTPException(409, "The plan has changed since you loaded it. Reload and review it again.")
    keys = body.get("keys")
    if not isinstance(keys, list) or not keys:
        raise HTTPException(400, "Select at least one group")
    try:
        service.start_job(trigger="manual", scan=False, execute=True, keys=set(keys))
    except RuntimeError as e:
        raise _conflict(e)
    return {"started": True}


@app.post("/api/ignore")
async def ignore(body: dict = Body(...)):
    keys = body.get("keys") or []
    if service.busy:
        raise _conflict(RuntimeError("Wait for the running job to finish"))
    try:
        service.set_ignored([str(k) for k in keys], bool(body.get("ignore", True)))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/force")
async def force(body: dict = Body(...)):
    """Body: {"groups": [[asset ids], ...]}: sequences to stack even though detection didn't match them."""
    groups = body.get("groups")
    if not isinstance(groups, list) or not groups or not all(isinstance(g, list) for g in groups):
        raise HTTPException(400, "groups must be a list of asset id lists")
    if service.busy:
        raise _conflict(RuntimeError("Wait for the running job to finish"))
    try:
        return {"keys": service.force(groups)}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise _conflict(e)


@app.post("/api/unforce")
async def unforce(body: dict = Body(...)):
    if service.busy:
        raise _conflict(RuntimeError("Wait for the running job to finish"))
    service.unforce([str(k) for k in body.get("keys") or []])
    return {"ok": True}


@app.get("/api/forced")
async def forced():
    return [{"key": k, **v} for k, v in service.forced.items()]


@app.get("/api/ignored")
async def ignored():
    return [{"key": k, **v} for k, v in service.ignored.items()]


def _settings_response() -> dict:
    # "_locked": settings fixed by environment variables -> the variable's name (read-only in the UI)
    return {**asdict(service.settings), "_locked": {k: config.env_name(k) for k in config.env_settings()}}


@app.get("/api/settings")
async def get_settings():
    return _settings_response()


@app.put("/api/settings")
async def put_settings(body: dict = Body(...)):
    try:
        service.update_settings({k: v for k, v in body.items() if not k.startswith("_")})
        return _settings_response()
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})


@app.get("/api/history")
async def history():
    return service.history


@app.get("/api/thumb/{asset_id}")
async def thumb(asset_id: str):
    if not UUID_RE.match(asset_id):
        raise HTTPException(400, "bad asset id")
    try:
        data, ctype = await service.client.thumbnail(asset_id)
    except ImmichError as e:
        raise HTTPException(e.status or 502, str(e))
    return Response(content=data, media_type=ctype, headers={"Cache-Control": "private, max-age=86400"})
