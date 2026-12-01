"""Project adapter: everything about ONE project's formats lives in the project, behind this small protocol.

Production analytics (``lib/prod_analytics``) knows only generic contracts: tool events, tool job ledgers, the
ops / decisions / remediation JSONL logs, asset registries, Claude transcripts, FilmCrewCodex records and the
production-control store. How a project names its units, shots and clips, where it keeps extra ledgers, and which
checks it wants before a paid call is the project's own business. The project says so in ``series.json``::

    "production_analytics": {"active": true, "title": "My film", "adapter": "analytics/adapter.py"}

``adapter`` is a plain Python file, path relative to the series folder, loaded with importlib from that file
(never by import path: it is project code, not part of OpenMontage). It may define any of these functions; a
missing one falls back to the default adapter below.

``classify(path_or_id: str) -> dict | None``
    Attribute a file path, a tool shot id, an FCC unit id or a bare unit code. Returns a dict with the keys
    ``unit, unit_kind, shot, clip, component`` (any may be None); the optional extras ``season`` (int, default 1),
    ``op_type`` (the kind of a generated still: ``reference_image`` or ``frame_image``) and ``aliases`` (other clip
    names the same plan goes by) are used when present. ``None`` = not attributable (nothing is guessed).

``unit_kinds() -> list[str]``
    The unit kinds the project uses (validated in code when a unit is created; also the display order).

``ledgers() -> list[str]``
    Glob patterns, relative to the series folder, of tool job ledgers in the ``kling_cli_video`` jobs-ledger format
    (``{"jobs": {...}}``). ``**/kling_jobs.json`` is always read in addition.

``collectors() -> list[Callable[[sqlite3.Connection], int]]``
    Project-only sources, run by ``sync`` after the generic ones (names ``adapter:<function name>``).

``pre_submit(tool: str, inputs: dict) -> list[dict]``
    Project checks before a paid call; findings ``{"code", "severity": "HIGH"|"MEDIUM"|"LOW", "message"}``. A HIGH
    finding refuses the submit (``kling_cli_video``). It is called for every Kling command, image commands included
    (``inputs["command"]``): the adapter decides what applies. In a controlled project production control stays the
    authority; the adapter adds checks, it never replaces a refusal.

Default adapter (no ``adapter`` in series.json): one unit per project (unit = the project code, kind ``project``),
no shots or clips, no extra ledgers, no collectors, no pre_submit checks. Everything is still counted.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from typing import Any, Callable

from . import series_root

DEFAULT_KINDS = ["project"]
SEVERITIES = ("HIGH", "MEDIUM", "LOW")
_GENERIC_LEDGERS = ["**/kling_jobs.json"]
_FUNCS = ("classify", "unit_kinds", "ledgers", "collectors", "pre_submit")


class AdapterError(RuntimeError):
    """The project's adapter file cannot be loaded."""


_loaded: dict[str, Any] = {}      # absolute file -> (mtime_ns, module)
_override: Any = None             # tests / embedders: an object (or module) with the protocol functions


def load_file(path: Path) -> Any:
    """Import an adapter file by path (cached by modification time)."""
    p = Path(path).resolve()
    if not p.is_file():
        raise AdapterError(f"adapter file not found: {p}")
    key, stamp = str(p), p.stat().st_mtime_ns
    hit = _loaded.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    name = "_om_analytics_adapter_" + re.sub(r"\W", "_", key)
    spec = importlib.util.spec_from_file_location(name, p)
    if spec is None or spec.loader is None:
        raise AdapterError(f"adapter file cannot be imported: {p}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:  # noqa: BLE001
        sys.modules.pop(name, None)
        raise AdapterError(f"adapter {p} failed to load: {type(exc).__name__}: {exc}") from exc
    _loaded[key] = (stamp, mod)
    return mod


def use(obj: Any) -> None:
    """Force an adapter object (tests); ``use(None)`` goes back to the one named in series.json."""
    global _override
    _override = obj


def get() -> Any | None:
    """The project's adapter module, or None for the default adapter."""
    if _override is not None:
        return _override
    if series_root.CONFIG_ERROR is not None:       # two active series / a broken series.json: fail closed, never "no adapter"
        raise AdapterError(f"series configuration is in error, project checks cannot run: {series_root.CONFIG_ERROR}")
    cfg = series_root.CONFIG
    if cfg is None or not cfg.adapter:
        return None
    return load_file(cfg.series_dir / cfg.adapter)


def _call(name: str, *args: Any) -> tuple[bool, Any]:
    mod = get()
    fn = getattr(mod, name, None) if mod is not None else None
    if not callable(fn):
        return False, None
    return True, fn(*args)


# ---------------------------------------------------------------- the protocol, with the default adapter behind it

def project_code() -> str:
    cfg = series_root.CONFIG
    return cfg.code if cfg and cfg.code else series_root.current_root().name


def unit_kinds() -> list[str]:
    ok, kinds = _call("unit_kinds")
    return [str(k) for k in kinds] if ok and kinds else list(DEFAULT_KINDS)


def ledgers() -> list[str]:
    ok, globs = _call("ledgers")
    extra = [str(g) for g in globs] if ok and globs else []
    return _GENERIC_LEDGERS + [g for g in extra if g not in _GENERIC_LEDGERS]


def collectors() -> list[Callable]:
    ok, fns = _call("collectors")
    return list(fns) if ok and fns else []


def classify(path_or_id: str | None) -> dict | None:
    """The adapter's classification (normalized: all keys present), or None."""
    if not path_or_id:
        return None
    ok, res = _call("classify", str(path_or_id))
    if not ok:
        return None
    if not res:
        return None
    out = {"unit": None, "unit_kind": None, "shot": None, "clip": None, "component": None}
    out.update({k: v for k, v in dict(res).items() if v is not None})
    return out if out.get("unit") or out.get("component") or out.get("op_type") else None


def default_unit() -> str:
    return project_code()


def kind_of(code: str) -> str:
    """The kind of a unit code: from the adapter's classification, else (default adapter) 'project'."""
    c = classify(code)
    kinds = unit_kinds()
    if c and c.get("unit") == code and c.get("unit_kind") in kinds:
        return c["unit_kind"]
    if get() is None:
        return kinds[0]
    return "other" if "other" in kinds else kinds[-1]


def validate_kind(kind: str) -> str:
    kinds = unit_kinds()
    if kind not in kinds:
        raise ValueError(f"unit kind {kind!r} is not one of the adapter's unit_kinds() {kinds}")
    return kind


def kind_rank_sql(column: str) -> str:
    """SQL ``CASE`` ordering units by the adapter's kind order (unknown kinds last)."""
    kinds = unit_kinds()
    whens = " ".join(f"WHEN '{k.replace(chr(39), chr(39) * 2)}' THEN {i}" for i, k in enumerate(kinds))
    return f"CASE {column} {whens} ELSE {len(kinds)} END"


def pre_submit(tool: str, inputs: dict) -> list[dict]:
    """Project findings before a paid call. Findings are normalized; a malformed one is itself reported as HIGH."""
    ok, res = _call("pre_submit", tool, inputs)
    if not ok or not res:
        return []
    out = []
    for f in res:
        if not isinstance(f, dict) or not f.get("code") or f.get("severity") not in SEVERITIES:
            out.append({"code": "ADAPTER-FINDING", "severity": "HIGH",
                        "message": f"malformed finding from the project adapter: {f!r}"})
        else:
            out.append({"code": str(f["code"]), "severity": f["severity"], "message": str(f.get("message", ""))})
    return out


def has(name: str) -> bool:
    """True when the project's adapter defines this protocol function."""
    mod = get()
    return mod is not None and callable(getattr(mod, name, None))


def has_pre_submit() -> bool:
    mod = get()
    return mod is not None and callable(getattr(mod, "pre_submit", None))
