"""Settings (editable from the UI, persisted to DATA_DIR/settings.json) and environment config."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

def _env(name: str, default: str = "") -> str:
    """Environment value, treating empty as unset (compose passes empty strings for blank .env lines)."""
    return os.environ.get(name, "").strip() or default


DATA_DIR = Path(_env("DATA_DIR") or Path(__file__).resolve().parent.parent / "data")
IMMICH_URL = _env("IMMICH_URL", "http://immich-server:2283")
IMMICH_API_KEY = _env("IMMICH_API_KEY")
# URL your browser uses to reach Immich (for "open in Immich" links). Defaults to IMMICH_URL.
IMMICH_EXTERNAL_URL = _env("IMMICH_EXTERNAL_URL") or IMMICH_URL
UI_USERNAME = _env("UI_USERNAME")
UI_PASSWORD = _env("UI_PASSWORD")


@dataclass
class Settings:
    # --- schedule ---------------------------------------------------------
    schedule_enabled: bool = False
    schedule_interval_minutes: int = 60
    # "execute": scheduled runs apply changes; "preview": scheduled runs only build a plan for you to review
    schedule_mode: str = "execute"
    # Only scan photos taken in the last N days (0 = whole library). Used by scheduled runs and as the UI default.
    lookback_days: int = 30

    # --- what to stack ----------------------------------------------------
    enable_brackets: bool = True
    enable_pairs: bool = True
    # Replace existing stacks that conflict with a detected group
    override_existing: bool = True
    raw_extensions: list[str] = field(default_factory=lambda: ["arw"])
    jpeg_extensions: list[str] = field(default_factory=lambda: ["jpg", "jpeg"])

    # --- exposure brackets ------------------------------------------------
    bracket_sizes: list[int] = field(default_factory=lambda: [3, 5, 9])
    # Max seconds between consecutive frames of one bracket
    bracket_max_gap_seconds: float = 1.0
    # Min EV difference between darkest and brightest frame
    bracket_min_ev_spread: float = 1.0
    # "camera": frames must follow auto-bracketing order (base, darker, brighter, darker still, brighter still…)
    # "any": any order, as long as exposures are evenly spaced
    bracket_order: str = "camera"
    # Only detect brackets from these cameras (case-insensitive substring of make + model). Empty = any camera.
    bracket_cameras: list[str] = field(default_factory=list)
    bracket_require_same_focal_length: bool = True
    # "middle" = median exposure is the cover photo, "first" = first frame shot
    bracket_primary: str = "middle"

    # --- RAW + JPEG pairs -------------------------------------------------
    pair_max_time_diff_seconds: float = 2.0
    # "jpeg" or "raw": which file is the cover photo of a pair stack
    pair_primary: str = "jpeg"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Settings":
        base = cls()
        out: dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in data:
                continue
            default = getattr(base, f.name)
            out[f.name] = _coerce(data[f.name], default, f.name)
        s = cls(**{**asdict(base), **out})
        s.validate()
        return s

    def validate(self) -> None:
        if self.schedule_interval_minutes < 1:
            raise ValueError("schedule_interval_minutes must be at least 1")
        if self.schedule_mode not in ("execute", "preview"):
            raise ValueError("schedule_mode must be 'execute' or 'preview'")
        if self.lookback_days < 0:
            raise ValueError("lookback_days cannot be negative")
        if not self.bracket_sizes or any(n < 2 for n in self.bracket_sizes):
            raise ValueError("bracket_sizes must be a list of numbers >= 2")
        if self.bracket_order not in ("camera", "any"):
            raise ValueError("bracket_order must be 'camera' or 'any'")
        if self.bracket_primary not in ("middle", "first"):
            raise ValueError("bracket_primary must be 'middle' or 'first'")
        if self.pair_primary not in ("jpeg", "raw"):
            raise ValueError("pair_primary must be 'jpeg' or 'raw'")
        if self.bracket_max_gap_seconds <= 0 or self.pair_max_time_diff_seconds < 0:
            raise ValueError("time limits must be positive")
        if not self.raw_extensions or not self.jpeg_extensions:
            raise ValueError("raw_extensions and jpeg_extensions cannot be empty")
        if set(self.raw_extensions) & set(self.jpeg_extensions):
            raise ValueError("an extension cannot be both RAW and JPEG")


def _coerce(value: Any, default: Any, name: str) -> Any:
    try:
        if isinstance(default, bool):
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if isinstance(default, int):
            return int(value)
        if isinstance(default, float):
            return float(value)
        if isinstance(default, list):
            items = value.split(",") if isinstance(value, str) else list(value)
            items = [str(i).strip() for i in items if str(i).strip()]
            if default and isinstance(default[0], int):
                return sorted({int(i) for i in items})
            return [i.lower().lstrip(".") for i in items]
        return str(value)
    except (TypeError, ValueError) as e:
        raise ValueError(f"invalid value for {name}: {value!r}") from e


def env_name(field_name: str) -> str:
    """Every setting can be set with an environment variable of the same name in capitals."""
    return field_name.upper()


def env_settings() -> dict[str, Any]:
    """Settings fixed by environment variables. These win over the UI and settings.json."""
    out: dict[str, Any] = {}
    defaults = Settings()
    for f in fields(Settings):
        raw = _env(env_name(f.name))
        if raw:
            out[f.name] = _coerce(raw, getattr(defaults, f.name), env_name(f.name))
    return out


def _settings_file() -> dict[str, Any]:
    path = DATA_DIR / "settings.json"
    return json.loads(path.read_text()) if path.exists() else {}


def load_settings() -> Settings:
    """defaults <- settings.json (saved from the UI) <- environment variables"""
    return Settings.from_dict({**_settings_file(), **env_settings()})


def save_settings(s: Settings) -> None:
    # Don't write environment-fixed values into the file: if the variable is removed later,
    # the setting falls back to what was saved from the UI, not a stale copy of the env value.
    data = _settings_file()
    locked = env_settings()
    data.update({k: v for k, v in asdict(s).items() if k not in locked})
    write_json(DATA_DIR / "settings.json", data)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)
