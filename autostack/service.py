"""Scan / execute / schedule orchestration and persisted state."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config
from .config import Settings
from .immich import ImmichClient, ImmichError
from .planner import (
    ACTIONABLE,
    Asset,
    Group,
    annotate,
    detect_groups,
    group_key,
    stack_members,
    summarize,
)

log = logging.getLogger("autostack")
HISTORY_LIMIT = 100
PLAN_FILE = "plan.json.gz"
_EXIF_KEEP = ("dateTimeOriginal", "exposureTime", "fNumber", "iso", "focalLength", "make", "model")


def slim_stacks(stacks: list[dict]) -> list[dict]:
    """Keep only the stack fields the planner uses (the API returns full asset records)."""
    def asset(a: dict) -> dict:
        exif = a.get("exifInfo") or {}
        return {
            "id": a["id"],
            "originalFileName": a.get("originalFileName"),
            "originalPath": a.get("originalPath"),
            "fileCreatedAt": a.get("fileCreatedAt"),
            "exifInfo": {k: exif.get(k) for k in _EXIF_KEEP},
        }
    return [{"id": st["id"], "primaryAssetId": st.get("primaryAssetId"),
             "assets": [asset(a) for a in st.get("assets", [])]} for st in stacks]


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Plan:
    id: str
    created_at: str
    trigger: str
    lookback_days: int
    scanned: int
    settings: dict[str, Any]
    groups: list[Group]
    unmatched: list[dict]
    stacks: list[dict] = field(repr=False, default_factory=list)
    assets: list[Asset] = field(repr=False, default_factory=list)  # kept so the plan can be rebuilt without rescanning

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "trigger": self.trigger,
            "lookback_days": self.lookback_days,
            "scanned": self.scanned,
            "existing_stacks": len(self.stacks),
            "summary": summarize(self.groups),
            "groups": [g.to_dict() for g in self.groups],
            "unmatched": self.unmatched,
        }


class Service:
    def __init__(self) -> None:
        self.settings = config.load_settings()
        self.client = ImmichClient(config.IMMICH_URL, config.IMMICH_API_KEY)
        self.plan: Plan | None = None
        self.lock = asyncio.Lock()
        self.status: dict[str, Any] = {"phase": "idle", "message": "", "done": 0, "total": 0}
        self._wake = asyncio.Event()
        self.next_run: datetime | None = None
        self._conn: dict[str, Any] = {}
        self._conn_checked = 0.0
        state = self._load_state()
        self.ignored: dict[str, dict] = state.get("ignored", {})
        self.forced: dict[str, dict] = state.get("forced", {})
        self.history: list[dict] = state.get("history", [])
        self.last_scheduled_run: str | None = state.get("last_scheduled_run")
        self._load_plan()

    # --- persistence ----------------------------------------------------------
    @staticmethod
    def check_data_dir() -> None:
        """Fail at startup, with a clear message, if settings and state can't be saved."""
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            probe = config.DATA_DIR / ".write-test"
            probe.write_text("ok")
            probe.unlink()
        except OSError as e:
            raise SystemExit(
                f"Data folder {config.DATA_DIR} is not writable ({e}). "
                "Mount a writable volume there, e.g. `-v ./data:/data`."
            ) from e
        log.info("storing settings and state in %s", config.DATA_DIR)

    def _save_plan(self) -> None:
        """Keep the last scan so the Review tab survives restarts."""
        p = self.plan
        if not p:
            return
        data = {
            "version": 1, "id": p.id, "created_at": p.created_at, "trigger": p.trigger,
            "lookback_days": p.lookback_days, "scanned": p.scanned,
            "assets": [asdict(a) for a in p.assets], "stacks": p.stacks,
        }
        path = config.DATA_DIR / PLAN_FILE
        tmp = path.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        tmp.replace(path)

    def _load_plan(self) -> None:
        path = config.DATA_DIR / PLAN_FILE
        if not path.exists():
            return
        try:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                d = json.load(f)
            self.plan = Plan(
                id=d["id"], created_at=d["created_at"], trigger=d["trigger"],
                lookback_days=d["lookback_days"], scanned=d["scanned"], settings={},
                groups=[], unmatched=[], stacks=d["stacks"],
                assets=[Asset(**a) for a in d["assets"]],
            )
            self.rebuild_plan()
            log.info("restored last scan from %s (%d photos)", path, self.plan.scanned)
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning("could not restore last scan (%s); scan again", e)
            self.plan = None

    def _load_state(self) -> dict:
        path = config.DATA_DIR / "state.json"
        if path.exists():
            try:
                return json.loads(path.read_text())
            except ValueError:
                log.warning("state.json is unreadable; starting fresh")
        return {}

    def _save_state(self) -> None:
        config.write_json(config.DATA_DIR / "state.json", {
            "ignored": self.ignored,
            "forced": self.forced,
            "history": self.history[:HISTORY_LIMIT],
            "last_scheduled_run": self.last_scheduled_run,
        })

    def update_settings(self, data: dict) -> Settings:
        # Values fixed by environment variables can't be changed from the UI
        merged = {**asdict(self.settings), **data, **config.env_settings()}
        self.settings = Settings.from_dict(merged)
        config.save_settings(self.settings)
        self._wake.set()  # reschedule
        if not self.busy:
            self.rebuild_plan()  # show the effect right away (scan window changes still need a rescan)
        return self.settings

    # --- status -----------------------------------------------------------------
    @property
    def busy(self) -> bool:
        return self.lock.locked()

    def _set_status(self, phase: str, message: str = "", done: int = 0, total: int = 0) -> None:
        self.status = {"phase": phase, "message": message, "done": done, "total": total}

    async def connection(self, force: bool = False) -> dict[str, Any]:
        if not config.IMMICH_API_KEY:
            return {"ok": False, "error": "IMMICH_API_KEY is not set"}
        if force or time.monotonic() - self._conn_checked > 60:
            try:
                version = await self.client.server_version()
                await self.client.check_access()
                try:  # needs user.read, which the tool doesn't otherwise need
                    me = await self.client.me()
                    user = me.get("name") or me.get("email")
                except ImmichError:
                    user = None
                self._conn = {"ok": True, "user": user, "version": version}
            except ImmichError as e:
                self._conn = {"ok": False, "error": str(e)}
            self._conn_checked = time.monotonic()
        return self._conn

    # --- scan ---------------------------------------------------------------------
    async def scan(self, trigger: str, lookback_days: int | None = None) -> Plan:
        s = self.settings
        days = s.lookback_days if lookback_days is None else lookback_days
        taken_after = _now() - timedelta(days=days) if days > 0 else None

        self._set_status("scanning", "Fetching photos from Immich…")

        def progress(n: int) -> None:
            self._set_status("scanning", f"Fetched {n:,} photos…", n, 0)

        assets = [Asset.from_api(d) for d in await self.client.search_images(taken_after, progress)]
        self._set_status("scanning", "Fetching existing stacks…", len(assets))
        stacks = slim_stacks(await self.client.list_stacks())
        self._set_status("scanning", "Detecting groups…", len(assets))
        groups, unmatched = detect_groups(assets, s, self.forced)
        annotate(groups, stacks, s, set(self.ignored))
        self.plan = Plan(
            id=uuid.uuid4().hex[:12],
            created_at=_now().isoformat(),
            trigger=trigger,
            lookback_days=days,
            scanned=len(assets),
            settings=asdict(s),
            groups=groups,
            unmatched=unmatched,
            stacks=stacks,
            assets=assets,
        )
        return self.plan

    def rebuild_plan(self) -> None:
        """Re-run detection on the photos from the last scan (after forcing, un-forcing or settings changes)."""
        if not self.plan:
            return
        groups, unmatched = detect_groups(self.plan.assets, self.settings, self.forced)
        annotate(groups, self.plan.stacks, self.settings, set(self.ignored))
        self.plan.groups, self.plan.unmatched = groups, unmatched
        self.plan.settings = asdict(self.settings)

    # --- forced groups -----------------------------------------------------------
    def force(self, asset_id_lists: list[list[str]]) -> list[str]:
        """Remember sequences the user wants stacked regardless of detection. Returns their group keys."""
        if not self.plan:
            raise RuntimeError("No plan: scan first")
        known = {a.id: a for a in self.plan.assets}
        claimed = {i for f in self.forced.values() for i in f["asset_ids"]}
        keys = []
        for ids in asset_id_lists:
            ids = list(dict.fromkeys(str(i) for i in ids))
            if len(ids) < 2:
                raise ValueError("A stack needs at least 2 photos")
            missing = [i for i in ids if i not in known]
            if missing:
                raise ValueError(f"{len(missing)} photo(s) are not in the current scan")
            taken = [i for i in ids if i in claimed]
            if taken:
                raise ValueError(f"{known[taken[0]].name} is already in a forced stack")
            members = sorted((known[i] for i in ids), key=lambda a: (a.taken or 0, a.name))
            key = group_key(ids)
            self.forced[key] = {
                "asset_ids": [a.id for a in members],
                "names": [a.name for a in members],
                "taken": members[0].summary()["taken"],
                "forced_at": _now().isoformat(),
            }
            self.ignored.pop(key, None)
            claimed.update(ids)
            keys.append(key)
        self._save_state()
        self.rebuild_plan()
        return keys

    def unforce(self, keys: list[str]) -> None:
        for k in keys:
            self.forced.pop(k, None)
            self.ignored.pop(k, None)  # an ignore on the forced group makes no sense once it's gone
        self._save_state()
        self.rebuild_plan()

    # --- execute ------------------------------------------------------------------
    async def execute(self, keys: set[str] | None) -> dict[str, Any]:
        """Apply the plan's actionable groups (all of them when keys is None)."""
        if not self.plan:
            raise RuntimeError("No plan: scan first")
        s = self.settings
        groups = [
            g for g in self.plan.groups
            if g.action in ACTIONABLE and g.key not in self.ignored and (keys is None or g.key in keys)
        ]
        result: dict[str, Any] = {"created": 0, "replaced": 0, "primary_updated": 0, "unchanged": 0,
                                  "skipped": 0, "failed": 0, "stacks_removed": 0, "errors": []}
        self._set_status("executing", "Refreshing existing stacks…", 0, len(groups))
        # Re-read stacks so we act on the current state, not the one at scan time
        stacks = await self.client.list_stacks()
        by_asset: dict[str, dict] = {aid: st for st in stacks for aid in stack_members(st)}

        for i, g in enumerate(groups, 1):
            self._set_status("executing", f"{g.title} ({i}/{len(groups)})", i - 1, len(groups))
            ids = {a.id for a in g.assets}
            touching = {by_asset[a]["id"]: by_asset[a] for a in ids if a in by_asset}
            try:
                if len(touching) == 1 and set(stack_members(next(iter(touching.values())))) == ids:
                    st = next(iter(touching.values()))
                    if st.get("primaryAssetId") == g.primary_id:
                        result["unchanged"] += 1
                    else:
                        await self.client.set_primary(st["id"], g.primary_id)
                        st["primaryAssetId"] = g.primary_id
                        result["primary_updated"] += 1
                    continue
                if touching and not s.override_existing:
                    result["skipped"] += 1
                    continue
                for st in touching.values():
                    await self.client.delete_stack(st["id"])
                    result["stacks_removed"] += 1
                    for aid in stack_members(st):
                        by_asset.pop(aid, None)
                new = await self.client.create_stack(g.ordered_ids)
                record = {"id": new["id"], "primaryAssetId": g.primary_id, "assets": [{"id": a} for a in ids]}
                for aid in ids:
                    by_asset[aid] = record
                result["replaced" if touching else "created"] += 1
            except ImmichError as e:
                result["failed"] += 1
                if len(result["errors"]) < 50:
                    result["errors"].append(f"{g.title} [{', '.join(a.name for a in g.assets)}]: {e}")
                log.warning("group %s failed: %s", g.key, e)

        # Refresh the plan's view of the world
        self._set_status("executing", "Refreshing plan…", len(groups), len(groups))
        try:
            self.plan.stacks = slim_stacks(await self.client.list_stacks())
            annotate(self.plan.groups, self.plan.stacks, s, set(self.ignored))
        except ImmichError as e:
            log.warning("could not refresh stacks after execute: %s", e)
        return result

    # --- ignore list --------------------------------------------------------------
    def set_ignored(self, keys: list[str], ignore: bool) -> None:
        by_key = {g.key: g for g in self.plan.groups} if self.plan else {}
        if ignore:
            # "Ignore" (never stack) contradicts "forced" (always stack together)
            forced = [k for k in keys if (by_key.get(k) and by_key[k].kind == "forced") or k in self.forced]
            if forced:
                raise ValueError(
                    f"{len(forced)} selected group(s) are forced stacks. Use \"Remove forced stack\" instead of ignoring them."
                )
        for k in keys:
            if ignore:
                g = by_key.get(k)
                self.ignored[k] = {
                    "title": g.title if g else "",
                    "names": [a.name for a in g.assets] if g else [],
                    "taken": g.to_dict()["taken"] if g else None,
                    "ignored_at": _now().isoformat(),
                }
            else:
                self.ignored.pop(k, None)
        self._save_state()
        if self.plan:
            annotate(self.plan.groups, self.plan.stacks, self.settings, set(self.ignored))

    # --- jobs (locked, recorded in history) -----------------------------------------
    def _record(self, entry: dict) -> None:
        self.history.insert(0, entry)
        del self.history[HISTORY_LIMIT:]
        self._save_state()

    async def run_job(self, trigger: str, *, scan: bool, execute: bool,
                      lookback_days: int | None = None, keys: set[str] | None = None) -> None:
        if self.lock.locked():
            raise RuntimeError("Another job is running")
        async with self.lock:
            started = time.monotonic()
            entry: dict[str, Any] = {"time": _now().isoformat(), "trigger": trigger,
                                     "type": "scan+execute" if scan and execute else "execute" if execute else "scan"}
            try:
                if scan:
                    plan = await self.scan(trigger, lookback_days)
                    entry["scanned"] = plan.scanned
                    entry["lookback_days"] = plan.lookback_days
                    entry["plan"] = summarize(plan.groups)
                if execute:
                    entry["result"] = await self.execute(keys)
                if self.plan:
                    self._set_status(self.status["phase"], "Saving…")
                    await asyncio.to_thread(self._save_plan)
                entry["ok"] = not entry.get("result", {}).get("failed")
            except (ImmichError, RuntimeError) as e:
                entry["ok"] = False
                entry["error"] = str(e)
                log.error("%s job failed: %s", trigger, e)
            except Exception as e:  # keep the service alive whatever happens
                entry["ok"] = False
                entry["error"] = f"{e.__class__.__name__}: {e}"
                log.exception("%s job crashed", trigger)
            finally:
                entry["duration_s"] = round(time.monotonic() - started, 1)
                self._set_status("idle", entry.get("error", ""))
                self._record(entry)

    def start_job(self, **kw: Any) -> None:
        if self.lock.locked():
            raise RuntimeError("Another job is running")
        asyncio.create_task(self.run_job(**kw))

    # --- scheduler ------------------------------------------------------------------
    async def scheduler_loop(self) -> None:
        while True:
            s = self.settings
            timeout = None
            if s.schedule_enabled:
                interval = timedelta(minutes=s.schedule_interval_minutes)
                last = datetime.fromisoformat(self.last_scheduled_run) if self.last_scheduled_run else None
                self.next_run = (last + interval) if last else _now() + timedelta(minutes=1)
                timeout = max(0.0, (self.next_run - _now()).total_seconds())
            else:
                self.next_run = None
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
                self._wake.clear()
                continue  # settings changed: recompute
            except TimeoutError:
                pass
            self.last_scheduled_run = _now().isoformat()
            self._save_state()
            if self.lock.locked():
                log.info("scheduled run skipped: another job is running")
                continue
            log.info("scheduled run starting (mode=%s)", s.schedule_mode)
            await self.run_job("schedule", scan=True, execute=s.schedule_mode == "execute")
