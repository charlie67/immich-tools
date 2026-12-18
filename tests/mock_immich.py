"""A tiny fake Immich server for trying the auto stacker end to end.

    .venv/bin/uvicorn tests.mock_immich:app --port 2299

Stack creation mimics the real server: a primary of an existing stack passed to POST /stacks
merges that stack in; children are silently moved out of their old stack.
"""

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import Body, FastAPI, HTTPException, Response

app = FastAPI()
T0 = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=3)
ASSETS: dict[str, dict] = {}
STACK_OF: dict[str, str] = {}      # asset id -> stack id
STACKS: dict[str, dict] = {}       # stack id -> {"primary": id}
_counter = [1000]


def _add(name, t, exposure="1/125", f=8.0, iso=100, focal=24.0):
    aid = str(uuid.uuid4())
    when = (T0 + timedelta(seconds=t)).isoformat().replace("+00:00", "Z")
    ASSETS[aid] = {
        "id": aid, "type": "IMAGE", "originalFileName": name, "originalPath": f"/library/2026/{name}",
        "fileCreatedAt": when, "localDateTime": when,
        "exifInfo": {"make": "SONY", "model": "ILCE-7M4", "exposureTime": exposure, "fNumber": f,
                     "iso": iso, "focalLength": focal, "dateTimeOriginal": when},
    }
    return aid


def _shoot(t, exposures, exts=("ARW", "JPG"), step=0.25, **kw):
    frames = []
    for i, e in enumerate(exposures):
        _counter[0] += 1
        frames.append({ext: _add(f"DSC{_counter[0]:05d}.{ext}", t + i * step, exposure=e, **kw) for ext in exts})
    return frames


def _stack(ids):
    sid = str(uuid.uuid4())
    STACKS[sid] = {"primary": ids[0]}
    for a in ids:
        STACK_OF[a] = sid
    return sid


def seed():
    # 5-frame bracket, RAW+JPEG, unstacked
    _shoot(0, ["1/125", "1/250", "1/60", "1/500", "1/30"])
    # 3-frame bracket previously stacked as RAW+JPEG pairs -> should be replaced by bracket stacks
    for fr in _shoot(600, ["1/250", "1/500", "1/125"]):
        _stack([fr["JPG"], fr["ARW"]])
    # 9-frame JPEG-only bracket
    _shoot(1200, ["1/100", "1/200", "1/50", "1/400", "1/25", "1/800", "1/13", "1/1600", "1/6"], exts=("JPG",))
    # 3-frame RAW-only bracket, already correctly stacked (middle exposure primary)
    fr = _shoot(1800, ["1/200", "1/400", "1/100"], exts=("ARW",))
    _stack([fr[0]["ARW"], fr[1]["ARW"], fr[2]["ARW"]])
    # 4-frame varying sequence: matches no bracket size
    _shoot(2400, ["1/100", "1/200", "1/50", "1/25"], exts=("ARW",))
    # ordinary RAW+JPEG singles taken minutes apart
    pairs = [_shoot(3000 + i * 90, ["1/320"])[0] for i in range(14)]
    _stack([pairs[0]["JPG"], pairs[0]["ARW"]])                  # already correct
    _stack([pairs[1]["ARW"], pairs[1]["JPG"]])                  # RAW is primary -> change cover
    stray = _add("IMG_0042.HEIC", 3095)
    _stack([pairs[2]["JPG"], stray])                             # wrong stack -> replace, stray orphaned
    # JPEG-only and RAW-only singles
    _shoot(5000, ["1/60"], exts=("JPG",))
    _shoot(5100, ["1/60"], exts=("ARW",))
    # a burst at constant exposure (not a bracket)
    _shoot(6000, ["1/1000"] * 6, exts=("JPG",), step=0.1)


seed()


def _members(sid):
    return [a for a, s in STACK_OF.items() if s == sid]


def _stack_dto(sid):
    p = STACKS[sid]["primary"]
    return {"id": sid, "primaryAssetId": p, "assets": [ASSETS[a] for a in sorted(_members(sid), key=lambda a: a != p)]}


@app.get("/api/users/me")
def me():
    return {"id": "u1", "name": "Mock User", "email": "mock@example.com"}


@app.get("/api/server/version")
def version():
    return {"major": 2, "minor": 4, "patch": 0}


@app.post("/api/search/metadata")
def search(body: dict = Body(...)):
    page, size = body.get("page", 1), min(body.get("size", 250), 1000)
    items = sorted(ASSETS.values(), key=lambda a: a["fileCreatedAt"])
    if body.get("takenAfter"):
        cutoff = datetime.fromisoformat(body["takenAfter"].replace("Z", "+00:00"))
        items = [a for a in items if datetime.fromisoformat(a["fileCreatedAt"].replace("Z", "+00:00")) >= cutoff]
    chunk = items[(page - 1) * size: page * size]
    out = [a if body.get("withExif") else {k: v for k, v in a.items() if k != "exifInfo"} for a in chunk]
    return {"assets": {"items": out, "count": len(out), "total": len(items),
                       "nextPage": str(page + 1) if page * size < len(items) else None}}


@app.get("/api/stacks")
def list_stacks():
    return [_stack_dto(s) for s in STACKS]


@app.post("/api/stacks")
def create_stack(body: dict = Body(...)):
    ids = body["assetIds"]
    if len(ids) < 2 or any(a not in ASSETS for a in ids):
        raise HTTPException(400, "bad assetIds")
    merged = set(ids)
    for sid in [s for s, v in STACKS.items() if v["primary"] in ids]:  # real server merges these
        merged.update(_members(sid))
        del STACKS[sid]
    sid = str(uuid.uuid4())
    STACKS[sid] = {"primary": ids[0]}
    for a in merged:
        STACK_OF[a] = sid  # children silently leave their old stack
    return _stack_dto(sid)


@app.patch("/api/stacks/{sid}")
def update_stack(sid: str, body: dict = Body(...)):
    if sid not in STACKS or body.get("primaryAssetId") not in _members(sid):
        raise HTTPException(400, "bad request")
    STACKS[sid]["primary"] = body["primaryAssetId"]
    return _stack_dto(sid)


@app.delete("/api/stacks/{sid}", status_code=204)
def delete_stack(sid: str):
    if sid not in STACKS:
        raise HTTPException(404, "not found")
    del STACKS[sid]
    for a in _members(sid):
        del STACK_OF[a]


@app.get("/api/assets/{aid}/thumbnail")
def thumb(aid: str):
    a = ASSETS.get(aid)
    if not a:
        raise HTTPException(404)
    e = a["exifInfo"]["exposureTime"]
    n, _, d = e.partition("/")
    t = float(n) / float(d or 1)
    light = max(12, min(88, 50 + 12 * (len(bin(int(1 / t))) - 2 - 7) * -1))  # brighter for longer exposures
    hue = int(hashlib.md5(a["originalFileName"][:8].encode()).hexdigest()[:2], 16) * 360 // 255
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="256" height="192"><rect width="256" height="192" fill="hsl({hue},45%,{light}%)"/>
<circle cx="190" cy="60" r="28" fill="hsl(45,90%,{min(95, light + 20)}%)"/><path d="M0 192 L80 110 L140 160 L200 100 L256 150 L256 192Z" fill="hsl({hue},35%,{max(5, light - 25)}%)"/>
<text x="10" y="24" font-family="sans-serif" font-size="16" fill="#fff">{a["originalFileName"]}</text><text x="10" y="44" font-family="sans-serif" font-size="14" fill="#fff">{e}s</text></svg>"""
    return Response(svg, media_type="image/svg+xml")
