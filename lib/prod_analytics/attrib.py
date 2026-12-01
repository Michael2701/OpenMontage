"""Attribute a file path / tool input to a production unit, shot and clip (no guessing beyond what the project's
adapter says). The patterns themselves live in the project's adapter (adapter.py ``classify``); with no adapter a
file inside the series folder belongs to the project's single unit."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from . import adapter, series_root


@dataclass
class Attribution:
    unit: str | None = None
    shot: str | None = None
    clip: str | None = None
    season: int = 1
    kind: str | None = None
    component: str | None = None
    op_type: str | None = None
    aliases: tuple[str, ...] = ()


def _default_classify(s: str) -> dict | None:
    """Default adapter: one unit per project; a path inside the series folder belongs to it."""
    code = adapter.default_unit()
    if s == code:
        return {"unit": code, "unit_kind": adapter.DEFAULT_KINDS[0]}
    if "/" in s:
        try:
            p = Path(s).expanduser()
            if p.is_absolute() and p.resolve().is_relative_to(series_root.current_root().resolve()):
                return {"unit": code, "unit_kind": adapter.DEFAULT_KINDS[0]}
        except (OSError, ValueError):
            pass
    return None


def classify(s: str | None) -> Attribution:
    if not s:
        return Attribution()
    mod = adapter.get()
    if mod is None or not callable(getattr(mod, "classify", None)):
        c = _default_classify(str(s))
    else:
        c = adapter.classify(s)
    if not c:
        return Attribution()
    return Attribution(unit=c.get("unit"), shot=c.get("shot"), clip=c.get("clip"), season=int(c.get("season") or 1),
                       kind=c.get("unit_kind"), component=c.get("component"), op_type=c.get("op_type"),
                       aliases=tuple(c.get("aliases") or ()))


def from_path(path: str | None) -> Attribution:
    return classify(str(path)) if path else Attribution()


def image_op_type(path: str | None) -> str:
    """op_type of a generated still, as the adapter says (e.g. by the folder it lives in); else 'frame_image'."""
    return classify(str(path)).op_type or "frame_image" if path else "frame_image"


def from_kling_shot_id(shot_id: str | None) -> Attribution:
    """Attribution of a tool shot id (the adapter reads the project's id scheme)."""
    return classify(shot_id) if shot_id else Attribution()


def from_inputs(obj: Any) -> Attribution:
    """First attributable path found anywhere in a (nested) tool input / hook payload."""
    best = Attribution()
    for s in _strings(obj):
        if not _pathlike(s):
            continue
        a = from_path(s if s.startswith("/") else "/" + s)
        if a.unit and (best.unit is None or (a.shot and not best.shot)):
            best = a
            if a.shot:
                break
    return best


def _pathlike(tok: str) -> bool:
    """An absolute path, or a relative one that starts inside the series folder or the repository."""
    if tok.startswith("/"):
        return True
    first = tok.split("/", 1)[0]
    if not first or first in (".", ".."):
        return False
    if first == "projects":            # OpenMontage's canonical projects root, whether or not it exists here
        return True
    from lib.paths import REPO_ROOT
    return (series_root.current_root() / first).is_dir() or (REPO_ROOT / first).is_dir()


def _strings(obj: Any, depth: int = 0) -> Iterable[str]:
    if depth > 6:
        return
    if isinstance(obj, str):
        for tok in re.split(r"[\s'\"=,;()]+", obj):
            if "/" in tok:
                yield tok
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v, depth + 1)
