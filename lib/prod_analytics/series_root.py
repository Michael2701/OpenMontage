"""Which series production analytics works on — read from data, not hard-coded.

The active series is the one whose ``projects/_series/<id>/series.json`` has
``"production_analytics": {"active": true, ...}`` (schema: schemas/series/series.schema.json). Its folder holds the
analytics DB (``<series>/analytics/production.db``), the ops log and the face gallery cache; ``since`` is the UTC start
of counting (older Claude sessions are not counted); ``extra_transcript_dirs`` lists Claude Code transcript folders of
sessions run for this series outside the OpenMontage folder; ``registries`` lists its asset registries (glob patterns
relative to the series folder, default ``shared/season_*/registry.json``), the source of owner decisions.

``title`` is the project's display name (default: the series folder name), ``code`` the stable project code stored in
the analytics DB (default: the folder name; set it when a DB already holds rows under another code), ``adapter`` the
path of the project's adapter module relative to the series folder (see adapter.py) and ``faces`` optional face-match
thresholds (faces.py).

Override for tests or one-off runs: ``OM_ANALYTICS_SERIES_DIR=<series folder>`` (its series.json is read if present;
the old name ``LEGACY_SERIES_DIR`` still works for one release and warns).
Exactly one active series is allowed; two (or an unreadable series.json) is a configuration error, raised by
:func:`require` — never at import. With none, ``CONFIG`` is None and :func:`require` explains how to set one.
"""
from __future__ import annotations

import json
import os
import warnings
from dataclasses import dataclass, field
from pathlib import Path

from lib.paths import PROJECTS_DIR

SERIES_FILE = "series.json"
DEFAULT_REGISTRIES = ("shared/season_*/registry.json",)   # legacy layout; a series may list its own (glob patterns)
EPOCH = "1970-01-01T00:00:00Z"


class SeriesConfigError(RuntimeError):
    """No usable production-analytics series configuration."""


def getenv(new: str, old: str, env: dict | None = None) -> str | None:
    """Value of an OM_ANALYTICS_* variable; the pre-rename LEGACY_* name is still read (one release) with a warning."""
    env = os.environ if env is None else env
    if env.get(new):
        return env[new]
    if env.get(old):
        warnings.warn(f"{old} is deprecated, use {new}", DeprecationWarning, stacklevel=2)
        return env[old]
    return None


@dataclass(frozen=True)
class SeriesConfig:
    series_dir: Path
    since: str = EPOCH
    extra_transcript_dirs: tuple[Path, ...] = field(default_factory=tuple)
    registries: tuple[str, ...] = DEFAULT_REGISTRIES
    title: str = ""
    code: str = ""
    adapter: str | None = None
    faces: dict = field(default_factory=dict)

    @property
    def analytics_dir(self) -> Path:
        return self.series_dir / "analytics"

    @property
    def char_dir(self) -> Path:
        """Approved character images for the face checks: characters/<name>/*.png."""
        return self.series_dir / "characters"

    @property
    def adapter_path(self) -> Path | None:
        return self.series_dir / self.adapter if self.adapter else None


def _section(series_dir: Path) -> dict | None:
    f = series_dir / SERIES_FILE
    if not f.is_file():
        return None
    try:
        return json.loads(f.read_text(encoding="utf-8")).get("production_analytics") or None
    except (json.JSONDecodeError, OSError) as exc:
        raise SeriesConfigError(f"{f}: unreadable ({exc})") from exc


def _config(series_dir: Path, section: dict | None) -> SeriesConfig:
    section = section or {}
    since = section.get("since") or EPOCH
    if not since.endswith("Z"):
        raise SeriesConfigError(f"{series_dir / SERIES_FILE}: production_analytics.since must be UTC ending in Z, "
                                f"got {since!r}")
    extra = tuple(Path(d).expanduser() for d in section.get("extra_transcript_dirs") or [])
    registries = section.get("registries", list(DEFAULT_REGISTRIES))
    if (not isinstance(registries, list) or not registries
            or not all(isinstance(r, str) and r.strip() and not r.startswith(("/", "~")) for r in registries)):
        raise SeriesConfigError(f"{series_dir / SERIES_FILE}: production_analytics.registries must be a non-empty list "
                                f"of glob patterns relative to the series folder, got {registries!r}")
    registries = tuple(registries)
    adapter = section.get("adapter")
    if adapter is not None and (not isinstance(adapter, str) or not adapter.strip() or adapter.startswith(("/", "~"))
                                or ".." in Path(adapter).parts):
        raise SeriesConfigError(f"{series_dir / SERIES_FILE}: production_analytics.adapter must be a path relative to "
                                f"the series folder, got {adapter!r}")
    faces = section.get("faces") or {}
    if not isinstance(faces, dict):
        raise SeriesConfigError(f"{series_dir / SERIES_FILE}: production_analytics.faces must be an object")
    name = series_dir.resolve().name or series_dir.name
    return SeriesConfig(series_dir=series_dir, since=since, extra_transcript_dirs=extra, registries=registries,
                        title=str(section.get("title") or name), code=str(section.get("code") or name),
                        adapter=adapter, faces=faces)


def resolve(projects_dir: Path | None = None, env: dict | None = None) -> SeriesConfig | None:
    """The active series' configuration, or None when no series is active."""
    env = os.environ if env is None else env
    override = getenv("OM_ANALYTICS_SERIES_DIR", "LEGACY_SERIES_DIR", env)
    if override:
        d = Path(override).expanduser()
        return _config(d, _section(d))
    root = (projects_dir or PROJECTS_DIR) / "_series"
    active = []
    if root.is_dir():
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            sec = _section(d)
            if sec and sec.get("active") is True:
                active.append((d, sec))
    if len(active) > 1:
        raise SeriesConfigError("more than one active production-analytics series: "
                                + ", ".join(str(d / SERIES_FILE) for d, _ in active))
    return _config(*active[0]) if active else None


# Resolved once at import, but a bad configuration never breaks importing: it is kept and raised by require(), so
# every entry point that needs the series (DB, sync, budget gate) fails loudly while unrelated imports keep working.
CONFIG: SeriesConfig | None = None
CONFIG_ERROR: SeriesConfigError | None = None
try:
    CONFIG = resolve()
except SeriesConfigError as _exc:
    CONFIG_ERROR = _exc


def require() -> SeriesConfig:
    if CONFIG_ERROR is not None:
        raise CONFIG_ERROR
    if CONFIG is None:
        raise SeriesConfigError('no active series: set "production_analytics": {"active": true} in '
                                "projects/_series/<id>/series.json (or OM_ANALYTICS_SERIES_DIR)")
    return CONFIG


# Module-level names used across lib/prod_analytics (tests monkeypatch them). Without an active series they point at
# a non-existent placeholder so imports never fail; entry points that write call require() first.
_PLACEHOLDER = PROJECTS_DIR / "_series" / "_no_active_series"
SERIES_ROOT: Path = CONFIG.series_dir if CONFIG else _PLACEHOLDER
SERIES_DIR = SERIES_ROOT          # alias kept for callers of the old name
ANALYTICS_DIR: Path = SERIES_ROOT / "analytics"
CHAR_DIR: Path = SERIES_ROOT / "characters"
SINCE: str = CONFIG.since if CONFIG else EPOCH
EXTRA_TRANSCRIPT_DIRS: list[Path] = list(CONFIG.extra_transcript_dirs) if CONFIG else []
REGISTRY_GLOBS: list[str] = list(CONFIG.registries if CONFIG else DEFAULT_REGISTRIES)


def current_root() -> Path:
    """The series folder in effect now (the resolved configuration, else the module-level placeholder)."""
    return CONFIG.series_dir if CONFIG else SERIES_ROOT
