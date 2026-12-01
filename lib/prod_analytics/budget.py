"""Budget consumption and the pre-submit check used by paid tools.

Budgets are the owner-signed delegations of the project (``control.py`` copies them); spend is the production-control
store's reservation ledger (``consumed``: the estimate while reserved/failed/unknown, the provider actual once known,
0 only when released). A project without delegations has no budget: nothing is allowed through this check.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import db


@dataclass
class BudgetStatus:
    scope: str                     # delegation id
    resource: str
    component: str | None          # operations the budget is limited to (comma-separated) or None = all
    limit: float
    spent: float                   # consumed by the control store's reservations under this delegation
    unknown: int                   # always 0: a reservation always has a consumed amount (kept for the API shape)
    statement: str | None
    units: list = field(default_factory=list)   # unit patterns the delegation covers
    expires_at: str | None = None

    @property
    def remaining(self) -> float:
        return round(self.limit - self.spent, 4)


def _covers(pattern: str, unit: str) -> bool:
    """A delegation scope pattern (a project unit id, may glob) covers an analytics unit when it matches the unit code,
    or names a part of it: the pattern's literal prefix starts with the code followed by a separator."""
    from lib.production_control.contract import glob_match
    if glob_match(pattern, unit):
        return True
    prefix = pattern.split("*", 1)[0].split("?", 1)[0]
    return prefix.startswith(unit) and (len(prefix) == len(unit) or not prefix[len(unit)].isalnum())


def _unit_covered(con, patterns: list[str], authority: str, unit: str) -> bool:
    if any(_covers(p, unit) for p in patterns):
        return True
    from . import adapter
    for (u,) in con.execute("SELECT DISTINCT unit FROM control_reservation WHERE authority=?", (authority,)):
        c = adapter.classify(u)
        if c and c.get("unit") == unit:
            return True
    return False


def covered_units(con) -> set[str]:
    """Analytics units that some active delegation covers (by pattern or by the units its reservations name)."""
    out: set[str] = set()
    rows = con.execute("SELECT DISTINCT delegation_id, scope_units FROM delegation_budget WHERE state='active'").fetchall()
    codes = [r[0] for r in con.execute("SELECT code FROM unit")]
    for r in rows:
        pats = json.loads(r["scope_units"])
        out |= {c for c in codes if _unit_covered(con, pats, r["delegation_id"], c)}
    return out


def status(con, unit: str | None = None) -> list[BudgetStatus]:
    out = []
    for b in con.execute("SELECT * FROM delegation_budget WHERE state='active' ORDER BY issued_at, delegation_id, resource"):
        pats = json.loads(b["scope_units"])
        if unit and not _unit_covered(con, pats, b["delegation_id"], unit):
            continue
        q = "SELECT COALESCE(SUM(consumed),0) FROM control_reservation WHERE authority=? AND resource=?"
        args: list = [b["delegation_id"], b["resource"]]
        if b["operations"]:
            ops = b["operations"].split(",")
            q += f" AND operation IN ({','.join('?' * len(ops))})"
            args += ops
        spent = con.execute(q, args).fetchone()[0]
        out.append(BudgetStatus(b["delegation_id"], b["resource"], b["operations"] or None, b["limit_amount"],
                                round(spent or 0, 4), 0, b["statement"], pats, b["expires_at"]))
    return out


def standalone_refusal() -> str | None:
    """Why an uncontrolled (standalone) paid call may not use this check, or None. When the active series is a
    controlled project (``.fcc/project.json``), spend is only visible in the production-control store, which a
    standalone call never writes to: its charges would never reduce the budget. Such a call is refused; paid work in
    a controlled project runs under production control."""
    from . import series_root
    try:
        root = series_root.require().series_dir
    except Exception:  # noqa: BLE001 - no series: nothing to protect here
        return None
    if (root / ".fcc" / "project.json").is_file():
        return (f"{root.name} is a controlled project (.fcc/project.json) but this call is not under production "
                "control, so its spend would never count against the signed budget; run it under production control")
    return None


def check(unit: str, resource: str, max_charge: float, component: str | None = None, con=None,
          operation: str | None = None) -> tuple[bool, str]:
    """True if `max_charge` fits every applicable budget of a valid signed delegation covering `unit`. No budget ->
    not allowed. `component` is accepted for old callers and ignored: delegations carry no components; an operation
    filter applies when `operation` is given."""
    con = con or db.connect()
    try:
        from . import control
        control.collect(con)           # read the signed records and the control store as they are now
    except Exception as exc:  # noqa: BLE001 - never decide on stale data
        return False, f"signed budgets could not be read ({type(exc).__name__}: {exc}): ask the owner"
    rows = [s for s in status(con, unit) if s.resource == resource
            and (operation is None or s.component is None or operation in s.component.split(","))]
    if not rows:
        return False, f"no signed delegation with a {resource} budget covers {unit}: ask the owner"
    for s in rows:
        if max_charge > s.remaining + 1e-9:
            return False, (f"{unit} {resource} under {s.scope}: needs {max_charge}, remaining {s.remaining} of {s.limit} "
                           f"(spent {s.spent}). Stop and ask the owner.")
    worst = min(rows, key=lambda s: s.remaining)
    return True, f"ok: {max_charge} of remaining {worst.remaining} ({worst.limit} signed under {worst.scope})"
