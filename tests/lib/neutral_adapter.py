"""A neutral synthetic project's analytics adapter (tests only): unit codes ``u01``, a layout of ``units/<unit>/`` and
``parts/<unit>_p<NN>/`` folders, shot ids ``u01-003A``. It exercises every function of the adapter protocol
(lib/prod_analytics/adapter.py) without any real project's formats."""
from __future__ import annotations

import re
from pathlib import Path

UNIT_KINDS = ["main", "extra", "library"]

_UNIT_PATTERNS = [
    (re.compile(r"/units/(u\d\d)(/|$)"), lambda m: m.group(1)),
    (re.compile(r"/parts/(u\d\d)_p\d\d(/|$)"), lambda m: m.group(1)),
    (re.compile(r"/parts/extras/(u\d\d)(/|$)"), lambda m: f"extra-{m.group(1)}"),
    (re.compile(r"/shared/library(/|$)"), lambda m: "library"),
]
_SHOT = re.compile(r"(?:^|[/_])sh(\d{3})_?([A-Z])?(?=[_.\-]|$)")
_PLAN = re.compile(r"^(\d{3})\.(\d+)(?=[_.\-])")
_ROLE_DIRS = {"refs": "reference_image", "frames": "frame_image"}
_FCC = re.compile(r"^(u\d\d)_p(\d\d)(?:/([0-9A-Za-z][\w.\-]*))?$")
_SHOT_ID = re.compile(r"^(u\d\d)-(\d{3})([A-Z]?)")
_CAL = re.compile(r"^(u\d\d)-cal-([A-Za-z0-9_.\-]+)$")
_UNIT_PREFIX = re.compile(r"^(u\d\d|extra-u\d\d)(?:-|$)")
_CODE = re.compile(r"^(u\d\d|extra-u\d\d|library)$")


def _kind(code: str) -> str:
    return "extra" if code.startswith("extra-") else "library" if code == "library" else "main"


def classify(s: str) -> dict | None:
    if _CODE.match(s):
        return {"unit": s, "unit_kind": _kind(s)}
    m = _FCC.match(s)
    if m:
        unit, plan = m.group(1), m.group(3)
        if not plan:
            return {"unit": unit, "unit_kind": "main"}
        shot = re.fullmatch(r"(\d{3})\.[0-9A-Za-z]+", plan)
        return {"unit": unit, "unit_kind": "main", "shot": shot.group(1) if shot else None, "clip": plan,
                "aliases": [plan, f"p{m.group(2)}-{plan}"]}
    if "/" not in s:
        c = _CAL.match(s)
        if c:
            return {"unit": c.group(1), "unit_kind": "main", "clip": "CAL-" + c.group(2), "component": "calibration",
                    "op_type": "frame_image"}
        m = _SHOT_ID.match(s)
        if m:
            return {"unit": m.group(1), "unit_kind": "main", "shot": m.group(2), "clip": m.group(2) + m.group(3),
                    "op_type": "frame_image"}
        u = _UNIT_PREFIX.match(s)
        if u:
            unit = u.group(1)
            return {"unit": unit, "unit_kind": _kind(unit), "clip": s[len(unit) + 1:] or None, "op_type": "frame_image"}
        return None
    p = "/" + s.lstrip("/")
    unit = None
    for rx, fn in _UNIT_PATTERNS:
        m = rx.search(p)
        if m:
            unit = fn(m)
            break
    op_type = next((_ROLE_DIRS[d] for d in reversed(p.split("/")[:-1]) if d in _ROLE_DIRS), None) \
        or ("frame_image" if unit and unit != "library" else "reference_image")
    out = {"unit": unit, "unit_kind": _kind(unit) if unit else None, "op_type": op_type}
    name = p.rsplit("/", 1)[-1]
    plan = _PLAN.match(name)
    if plan and unit and unit != "library":
        out.update(shot=plan.group(1), clip=f"{plan.group(1)}.{plan.group(2)}")
        return out
    m = _SHOT.search("/" + name)
    if m and unit and unit != "library":
        out.update(shot=m.group(1), clip=m.group(1) + (m.group(2) or ""))
    return out


def unit_kinds() -> list[str]:
    return list(UNIT_KINDS)


def ledgers() -> list[str]:
    return ["units/**/kling_jobs.json", "parts/**/kling_jobs.json"]


def collect_picks(con) -> int:
    """Project-only source: parts/<part>/picks.txt lists the clip files the edit uses (one path per line)."""
    from lib.prod_analytics import db
    from lib.prod_analytics.sources import pipeline
    n = 0
    for picks in sorted(pipeline.SERIES_ROOT.glob("parts/*/picks.txt")):
        for line in picks.read_text().split():
            f = pipeline.abspath(str(picks.parent / line))
            r = con.execute("SELECT s.id, a.unit_id, a.shot_id FROM asset s JOIN attempt a ON a.id=s.produced_by "
                            "WHERE s.path=?", (f,)).fetchone()
            if r and r[1] is not None:
                with db.tx(con):
                    con.execute("INSERT OR REPLACE INTO asset_use VALUES (?,?,?,?)", (r[0], r[1], r[2], "final_clip"))
                n += 1
    return n


def collectors():
    return [collect_picks]


def pre_submit(tool: str, inputs: dict) -> list[dict]:
    out = []
    if "FORBIDDEN" in str(inputs.get("prompt", "")):
        out.append({"code": "T-WORD", "severity": "HIGH", "message": "the prompt names a forbidden thing"})
    if "ODD" in str(inputs.get("prompt", "")):
        out.append({"code": "T-ODD", "severity": "MEDIUM", "message": "odd but allowed"})
    return out
