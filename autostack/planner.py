"""Detects stack groups (exposure brackets, RAW+JPEG pairs) and works out what to do with existing stacks.

Pure functions on plain data: no network access, so it is easy to test.
"""

from __future__ import annotations

import hashlib
import math
import posixpath
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable

from .config import Settings

# Actions a group can get
CREATE = "create"            # no existing stack touches these assets
REPLACE = "replace"          # existing stack(s) conflict: dissolve them, then create
SET_PRIMARY = "set_primary"  # already stacked exactly like this, only the cover photo differs
NOOP = "noop"                # already stacked exactly like this
SKIP_EXISTING = "skip_existing"  # conflicts with existing stack(s) and override is off
IGNORED = "ignored"          # user chose to ignore this group
ACTIONABLE = (CREATE, REPLACE, SET_PRIMARY)


@dataclass
class Asset:
    id: str
    name: str
    ext: str
    stem: str
    directory: str
    taken: float | None  # unix seconds
    camera: str
    exposure_str: str | None
    exposure_time: float | None
    f_number: float | None
    iso: int | None
    focal: float | None
    ev: float | None

    @classmethod
    def from_api(cls, d: dict[str, Any]) -> "Asset":
        exif = d.get("exifInfo") or {}
        name = d.get("originalFileName") or posixpath.basename(d.get("originalPath") or "") or d["id"]
        stem, _, ext = name.rpartition(".")
        if not stem:
            stem, ext = name, ""
        taken = _parse_time(exif.get("dateTimeOriginal")) or _parse_time(d.get("fileCreatedAt"))
        exposure_time = _parse_exposure(exif.get("exposureTime"))
        f_number = _num(exif.get("fNumber"))
        iso = _num(exif.get("iso"))
        camera = " ".join(x for x in (exif.get("make"), exif.get("model")) if x).strip()
        return cls(
            id=d["id"],
            name=name,
            ext=ext.lower(),
            stem=stem.lower(),
            directory=posixpath.dirname(d.get("originalPath") or ""),
            taken=taken,
            camera=camera,
            exposure_str=exif.get("exposureTime"),
            exposure_time=exposure_time,
            f_number=f_number,
            iso=int(iso) if iso else None,
            focal=_num(exif.get("focalLength")),
            ev=_exposure_value(exposure_time, f_number, iso),
        )

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "ext": self.ext,
            "taken": datetime.fromtimestamp(self.taken).astimezone().isoformat() if self.taken else None,
            "camera": self.camera,
            "exposure": self.exposure_str,
            "f": self.f_number,
            "iso": self.iso,
            "focal": self.focal,
            "ev": round(self.ev, 2) if self.ev is not None else None,
        }


def group_key(asset_ids: Iterable[str]) -> str:
    """Stable id for a set of assets, independent of order."""
    return hashlib.sha1(",".join(sorted(asset_ids)).encode()).hexdigest()[:16]


@dataclass
class Group:
    kind: str  # "bracket" | "pair" | "forced"
    title: str
    assets: list[Asset]
    primary_id: str
    detail: str = ""
    action: str = CREATE
    conflicts: list[dict[str, Any]] = field(default_factory=list)  # existing stacks touched
    orphans: list[dict[str, Any]] = field(default_factory=list)    # assets left unstacked by a replace
    forced_key: str | None = None  # set when the user forced this group

    @property
    def key(self) -> str:
        return group_key(a.id for a in self.assets)

    @property
    def ordered_ids(self) -> list[str]:
        """Primary first (Immich makes the first id the primary)."""
        return [self.primary_id] + [a.id for a in self.assets if a.id != self.primary_id]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "title": self.title,
            "detail": self.detail,
            "action": self.action,
            "primary_id": self.primary_id,
            "assets": [a.summary() for a in self.assets],
            "conflicts": self.conflicts,
            "orphans": self.orphans,
            "taken": self.assets[0].summary()["taken"],
            "camera": self.assets[0].camera,
            "forced_key": self.forced_key,
        }


# ---------------------------------------------------------------------------
# parsing helpers
# ---------------------------------------------------------------------------

def _parse_time(v: Any) -> float | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return f if f > 0 and math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _parse_exposure(v: Any) -> float | None:
    """Immich stores exposure time as a string like '1/250', '0.5' or '2'."""
    if v is None:
        return None
    s = str(v).strip().rstrip("s").strip()
    try:
        if "/" in s:
            n, d = s.split("/", 1)
            return _num(float(n) / float(d))
        return _num(s)
    except (ValueError, ZeroDivisionError):
        return None


def _exposure_value(t: float | None, f: float | None, iso: float | None) -> float | None:
    """Brightness of the exposure in stops (higher = brighter image)."""
    if not t:
        return None
    ev = math.log2(t)  # longer shutter = brighter
    if f:
        ev -= 2 * math.log2(f)
    if iso:
        ev += math.log2(iso / 100)
    return ev


def _fmt_ev(x: float) -> str:
    return f"{x:+.1f}".replace("+0.0", "0").replace("-0.0", "0")


# ---------------------------------------------------------------------------
# bracket detection
# ---------------------------------------------------------------------------

EV_DISTINCT = 0.2  # frames closer than this in EV count as the same exposure
# Max distance (EV) of any frame from an evenly spaced ladder. EXIF stores rounded nominal shutter
# speeds and apertures, so brackets that vary both (Program mode) are off by up to ~0.4 EV.
EV_LADDER_TOLERANCE = 0.4


def _ladder_error(evs: list[float]) -> float:
    """Largest residual of sorted EVs from their least-squares evenly spaced fit."""
    n = len(evs)
    xm, ym = (n - 1) / 2, sum(evs) / n
    sxx = sum((i - xm) ** 2 for i in range(n))
    slope = sum((i - xm) * (e - ym) for i, e in enumerate(evs)) / sxx
    return max(abs(e - (ym + slope * (i - xm))) for i, e in enumerate(evs))


def _follows_camera_order(frames: list[Asset]) -> bool:
    """Auto-bracketing order: base, darker, brighter, darker still, brighter still, …

    Only the direction and growth of each step are checked, not exact sizes: EXIF keeps rounded
    nominal shutter/aperture values, so in Program mode real steps can look 0.5 EV off.
    """
    base = frames[0].ev
    darkest = brightest = 0.0
    for i, a in enumerate(frames[1:], 1):
        rel = a.ev - base
        if i % 2:  # darker than every darker frame before it
            if rel > -(darkest + EV_DISTINCT):
                return False
            darkest = -rel
        else:      # brighter than every brighter frame before it
            if rel < brightest + EV_DISTINCT:
                return False
            brightest = rel
    return True


def is_bracket(frames: list[Asset], s: Settings) -> bool:
    if any(a.ev is None for a in frames):
        return False
    evs = sorted(a.ev for a in frames)
    steps = [b - a for a, b in zip(evs, evs[1:])]
    if any(st < EV_DISTINCT for st in steps):
        return False
    if evs[-1] - evs[0] < s.bracket_min_ev_spread - 1e-6:
        return False
    if s.bracket_order == "camera":
        return _follows_camera_order(frames)
    return _ladder_error(evs) <= EV_LADDER_TOLERANCE


def _looks_like_bracket_start(run: list[Asset], s: Settings) -> bool:
    """For reporting near misses only: a run that begins the way a bracket would."""
    if len(run) < 3:
        return False
    if s.bracket_order == "camera":
        return _follows_camera_order(run[:3])
    evs = [a.ev for a in run]
    return max(evs) - min(evs) >= s.bracket_min_ev_spread


def _split_runs(frames: list[Asset], s: Settings) -> list[list[Asset]]:
    frames = sorted(frames, key=lambda a: (a.camera, a.taken, a.name))
    runs: list[list[Asset]] = []
    cur: list[Asset] = []
    for a in frames:
        if cur:
            prev = cur[-1]
            new_run = (
                a.camera != prev.camera
                or a.taken - prev.taken > s.bracket_max_gap_seconds
                or (s.bracket_require_same_focal_length and a.focal != prev.focal)
            )
            if new_run:
                runs.append(cur)
                cur = []
        cur.append(a)
    if cur:
        runs.append(cur)
    return runs


def _partition(run: list[Asset], sizes: list[int], s: Settings) -> list[list[Asset]] | None:
    """Split a run exactly into consecutive valid brackets (largest sizes preferred), or None.

    Exact splits only: a run with a stray frame next to a bracket is not guessed at.
    """
    n = len(run)
    step: list[int | None] = [None] * (n + 1)
    ok = [False] * (n + 1)
    ok[n] = True
    for i in range(n - 1, -1, -1):
        for size in sizes:
            if i + size <= n and ok[i + size] and is_bracket(run[i : i + size], s):
                ok[i], step[i] = True, size
                break
    if not ok[0]:
        return None
    out, i = [], 0
    while i < n:
        out.append(run[i : i + step[i]])
        i += step[i]
    return out


def find_brackets(assets: Iterable[Asset], s: Settings) -> tuple[list[list[Asset]], list[list[Asset]]]:
    """Return (brackets, unmatched) where unmatched are runs of varying exposure that fit no bracket size."""
    sizes = sorted(set(s.bracket_sizes), reverse=True)
    cameras = [c.lower() for c in s.bracket_cameras]
    candidates = [
        a for a in assets
        if a.taken is not None and a.ev is not None
        and (not cameras or any(c in a.camera.lower() for c in cameras))
    ]
    brackets: list[list[Asset]] = []
    unmatched: list[list[Asset]] = []
    for run in _split_runs(candidates, s):
        if len(run) < 2:
            continue
        parts = _partition(run, sizes, s)
        if parts:
            brackets.extend(parts)
            continue
        if _looks_like_bracket_start(run, s):
            unmatched.append(run)
    return brackets, unmatched


def _bracket_group(frames: list[Asset], fmt: str, s: Settings) -> Group:
    camera = frames[0].camera or "unknown camera"
    parts = []
    if all(a.ev is not None for a in frames):
        by_ev = sorted(frames, key=lambda a: a.ev)
        primary = by_ev[len(by_ev) // 2] if s.bracket_primary == "middle" else frames[0]
        parts.append(f"EV {_fmt_ev(by_ev[0].ev - primary.ev)} … {_fmt_ev(by_ev[-1].ev - primary.ev)}")
    else:
        primary = frames[0]
    if all(a.taken is not None for a in frames):
        parts.append(f"{frames[-1].taken - frames[0].taken:.1f}s")
    parts.append(camera)
    return Group(
        kind="bracket",
        title=f"{fmt} bracket × {len(frames)}",
        assets=frames,
        primary_id=primary.id,
        detail=" · ".join(parts),
    )


# ---------------------------------------------------------------------------
# RAW + JPEG pairs
# ---------------------------------------------------------------------------

def find_pairs(raws: list[Asset], jpegs: list[Asset], s: Settings) -> list[tuple[Asset, Asset]]:
    by_stem: dict[str, list[Asset]] = {}
    for r in raws:
        by_stem.setdefault(r.stem, []).append(r)
    used: set[str] = set()
    pairs: list[tuple[Asset, Asset]] = []
    for j in sorted(jpegs, key=lambda a: (a.taken or 0, a.name)):
        best: tuple[float, Asset] | None = None
        for r in by_stem.get(j.stem, []):
            if r.id in used:
                continue
            if j.camera and r.camera and j.camera != r.camera:
                continue
            if j.taken is not None and r.taken is not None:
                diff = abs(j.taken - r.taken)
                if diff > s.pair_max_time_diff_seconds:
                    continue
            elif j.directory != r.directory:
                continue  # no timestamps to compare: only trust same-folder matches
            else:
                diff = s.pair_max_time_diff_seconds
            if best is None or diff < best[0]:
                best = (diff, r)
        if best:
            used.add(best[1].id)
            pairs.append((best[1], j))
    return pairs


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------

def detect_groups(
    items: list[Asset] | list[dict], s: Settings, forced: dict[str, dict] | None = None
) -> tuple[list[Group], list[dict]]:
    """Find groups. `forced` maps key -> {"asset_ids": [...]} for sequences the user chose to stack."""
    assets = [a if isinstance(a, Asset) else Asset.from_api(a) for a in items]
    raw_ext, jpg_ext = set(s.raw_extensions), set(s.jpeg_extensions)

    groups: list[Group] = []
    unmatched: list[dict] = []
    consumed: set[str] = set()

    # User-forced groups come first so detection never splits them up
    by_id = {a.id: a for a in assets}
    for fkey, f in (forced or {}).items():
        members = [by_id[i] for i in f.get("asset_ids", []) if i in by_id and i not in consumed]
        if len(members) < 2:
            continue  # photos deleted, or outside this scan's window
        members.sort(key=lambda a: (a.taken or 0, a.name))
        exts = {a.ext for a in members}
        fmt = ("JPEG" if members[0].ext in jpg_ext else members[0].ext.upper()) if len(exts) == 1 else "Mixed"
        g = _bracket_group(members, fmt, s)
        g.kind, g.title, g.forced_key = "forced", f"{fmt} sequence × {len(members)}", fkey
        groups.append(g)
        consumed.update(a.id for a in members)

    raws = [a for a in assets if a.ext in raw_ext and a.id not in consumed]
    jpegs = [a for a in assets if a.ext in jpg_ext and a.id not in consumed]

    if s.enable_brackets:
        for fmt, pool in (("RAW", raws), ("JPEG", jpegs)):
            brackets, loose = find_brackets(pool, s)
            for b in brackets:
                groups.append(_bracket_group(b, b[0].ext.upper() if fmt == "RAW" else "JPEG", s))
                consumed.update(a.id for a in b)
            for run in loose:
                unmatched.append({
                    "key": group_key(a.id for a in run),
                    "format": run[0].ext.upper() if fmt == "RAW" else "JPEG",
                    "count": len(run),
                    "taken": run[0].summary()["taken"],
                    "camera": run[0].camera,
                    "assets": [a.summary() for a in run],
                })

    if s.enable_pairs:
        free_raws = [a for a in raws if a.id not in consumed]
        free_jpegs = [a for a in jpegs if a.id not in consumed]
        for raw, jpg in find_pairs(free_raws, free_jpegs, s):
            primary = jpg if s.pair_primary == "jpeg" else raw
            pair = sorted([raw, jpg], key=lambda a: a.id != primary.id)
            groups.append(Group(
                kind="pair",
                title=f"{raw.ext.upper()} + {jpg.ext.upper()}",
                assets=pair,
                primary_id=primary.id,
                detail=f"{raw.stem.upper()} · {raw.camera or 'unknown camera'}",
            ))

    groups.sort(key=lambda g: (g.assets[0].taken or 0, g.assets[0].name))
    return groups, unmatched


def stack_members(stack: dict) -> list[str]:
    return [a["id"] for a in stack.get("assets", [])]


def annotate(groups: list[Group], stacks: list[dict], s: Settings, ignored: set[str]) -> None:
    """Decide each group's action relative to the stacks that already exist."""
    by_asset: dict[str, dict] = {}
    for st in stacks:
        for aid in stack_members(st):
            by_asset[aid] = st
    planned = {a.id for g in groups for a in g.assets}

    for g in groups:
        ids = {a.id for a in g.assets}
        touching: dict[str, dict] = {}
        for aid in ids:
            if aid in by_asset:
                touching[by_asset[aid]["id"]] = by_asset[aid]
        g.conflicts = [
            {"stack_id": st["id"], "primary_id": st.get("primaryAssetId"), "asset_count": len(stack_members(st))}
            for st in touching.values()
        ]
        g.orphans = []
        if g.key in ignored:
            g.action = IGNORED
        elif not touching:
            g.action = CREATE
        elif len(touching) == 1 and set(stack_members(next(iter(touching.values())))) == ids:
            st = next(iter(touching.values()))
            g.action = NOOP if st.get("primaryAssetId") == g.primary_id else SET_PRIMARY
        elif not s.override_existing:
            g.action = SKIP_EXISTING
        else:
            g.action = REPLACE
            for st in touching.values():
                for a in st.get("assets", []):
                    if a["id"] not in ids:
                        summary = Asset.from_api(a).summary()
                        summary["restacked"] = a["id"] in planned
                        g.orphans.append(summary)


def summarize(groups: list[Group]) -> dict[str, Any]:
    out: dict[str, Any] = {"total": len(groups), "by_action": {}, "by_kind": {}}
    for g in groups:
        out["by_action"][g.action] = out["by_action"].get(g.action, 0) + 1
        out["by_kind"][g.kind] = out["by_kind"].get(g.kind, 0) + 1
    out["actionable"] = sum(1 for g in groups if g.action in ACTIONABLE)
    return out
