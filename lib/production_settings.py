"""Machine/tool settings of the fork's production tools, read from ``production_settings.yaml`` at the repo root.

Precedence for every key: environment variable (if the key has one) > the YAML file > the built-in default below.
Paths expand ``~``. Use :func:`get` for one value, :func:`path` for a path. The file location itself can be changed
with ``OPENMONTAGE_PRODUCTION_SETTINGS`` (tests point it at a temporary file).

Series-specific settings are not here: see ``lib/prod_analytics/series_root.py`` (series.json) and the series'
own ``config/production.yaml``.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from lib.paths import REPO_ROOT

# key -> (built-in default, environment variable or None)
DEFAULTS: dict[str, tuple[Any, str | None]] = {
    "comfyui.url": ("http://127.0.0.1:8188", "COMFYUI_SERVER_URL"),
    "comfyui.models_dir": ("~/AI/ComfyUI/models", None),
    "resolve.container": ("davincibox", "RESOLVE_CONTAINER"),
    "resolve.cache_dir": ("~/.cache/openmontage/davinci_resolve", None),
    "kling.cli": ("kling", "KLING_CLI"),
    "kling.prices": ([], None),   # verified credit prices [{model, when, per, credits, source}] (kling_cli_video)
    "blender.executable": ("blender", "BLENDER_BIN"),
    "faces.opencv_zoo": ("~/AI/models/opencv_zoo", "OPENCV_ZOO"),
    "analytics.db_filename": ("production.db", None),
    "analytics.ops_log_filename": ("ops.jsonl", None),
    "analytics.dashboard_host": ("127.0.0.1", None),
    "analytics.dashboard_port": (8765, None),
    "analytics.locale": ("en", None),   # dashboard language: en | ru
    "analytics.claude_projects_dir": ("~/.claude/projects", None),
    "notify.call_owner": ("~/.claude/notify/call_owner.sh", None),
    "qc.geometry_radius_px": (12, None),
    "qc.geometry_min_matched": (0.5, None),
    "qc.geometry_max_median_px": (10.0, None),
    "pricing": ([], None),         # verified prices [{provider, model, unit, price, resource, effective_from, conditions, source}]
    "subscriptions": ([], None),  # fixed subscriptions [{provider, plan, monthly_usd, started_on, source}]
    "archives": ({}, None),   # {series_id: zip path} of series folders moved out of projects/_series
}


class SettingsError(RuntimeError):
    pass


def settings_file() -> Path:
    return Path(os.environ.get("OPENMONTAGE_PRODUCTION_SETTINGS") or REPO_ROOT / "production_settings.yaml")


@lru_cache(maxsize=None)
def _load(file: str) -> dict:
    p = Path(file)
    if not p.is_file():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise SettingsError(f"{p}: invalid YAML ({exc})") from exc
    if not isinstance(data, dict):
        raise SettingsError(f"{p}: top level must be a mapping")
    return data


def get(key: str) -> Any:
    if key not in DEFAULTS:
        raise KeyError(f"unknown production setting {key!r} (known: {', '.join(sorted(DEFAULTS))})")
    default, env = DEFAULTS[key]
    if env and os.environ.get(env):
        value: Any = os.environ[env]
    else:
        node: Any = _load(str(settings_file()))
        for part in key.split("."):
            node = node.get(part) if isinstance(node, dict) else None
            if node is None:
                break
        value = default if node is None else node
    if isinstance(default, dict) and not isinstance(value, dict):
        raise SettingsError(f"{key}: expected a mapping, got {value!r}")
    for kind in (float, int):   # numbers from YAML or env are coerced to the default's type
        if isinstance(default, kind) and not isinstance(default, bool):
            try:
                return kind(value)
            except (TypeError, ValueError) as exc:
                raise SettingsError(f"{key}: expected {kind.__name__}, got {value!r}") from exc
    return value


def is_set(key: str) -> bool:
    """True if the environment variable or the YAML file sets the key (not just the built-in default)."""
    if key not in DEFAULTS:
        raise KeyError(f"unknown production setting {key!r}")
    env = DEFAULTS[key][1]
    if env and os.environ.get(env):
        return True
    node: Any = _load(str(settings_file()))
    for part in key.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node is not None


def dashboard_address(host: str | None = None, port: int | None = None) -> tuple[str, int]:
    """(host, port) of the analytics dashboard: explicit values, else analytics.dashboard_host/port."""
    return host or get("analytics.dashboard_host"), port or get("analytics.dashboard_port")


def path(key: str) -> Path:
    return Path(str(get(key))).expanduser()


def reload() -> None:
    """Forget the cached file (after editing it in a running process, or in tests)."""
    _load.cache_clear()
