"""Preflight risk engine: design shots around known generation weak spots BEFORE paying for them.

The engine is generic; the RULES belong to the project (its adapter module defines ``PREFLIGHT_RULES``, a list of
:class:`Rule`). Every rule cites the knowledge entry (and through it the real attempts) that proved the weak spot.
Input: a clip plan JSON (``{"clips": [{clip, dur, prompt, resolution?, tail?, lines, lipsync, ...}]}``). Output: per
clip the risks, the evidence and the prescribed construction. A HIGH risk must be designed out before submit (split /
reframe / retime), not discovered by a paid attempt.

    python -m lib.prod_analytics preflight <clip plan json>        (rules: the project adapter's PREFLIGHT_RULES)
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import db


@dataclass
class Rule:
    code: str
    severity: str                      # HIGH = design it out before submit; MEDIUM = plan the mitigation; INFO = check
    knowledge: str | None
    title: str
    test: Callable[[dict], bool]
    prevention: str


@dataclass
class Finding:
    clip: str
    code: str
    severity: str
    title: str
    prevention: str
    knowledge: str | None
    evidence: list = field(default_factory=list)
    ack: str | None = None             # how the risk was designed out (plan field "preflight_ack": {code: text})


def adapter_rules() -> list[Rule]:
    from . import adapter
    mod = adapter.get()
    return list(getattr(mod, "PREFLIGHT_RULES", []) or []) if mod is not None else []


def check_plan(plan: dict, con=None, rules: list[Rule] | None = None) -> list[Finding]:
    con = con or db.connect()
    rules = adapter_rules() if rules is None else rules
    know = {r["code"]: json.loads(r["evidence_json"]) for r in con.execute("SELECT code, evidence_json FROM knowledge")}
    out = []
    for c in plan.get("clips", []):
        for r in rules:
            try:
                hit = r.test(c)
            except Exception:
                hit = False
            if hit:
                out.append(Finding(c.get("clip", "?"), r.code, r.severity, r.title, r.prevention, r.knowledge,
                                   know.get(r.knowledge, []) if r.knowledge else [],
                                   (c.get("preflight_ack") or {}).get(r.code)))
    return out


def format_findings(fs: list[Finding]) -> str:
    order = {"HIGH": 0, "MEDIUM": 1, "INFO": 2}
    lines = []
    for f in sorted(fs, key=lambda f: (f.clip, order[f.severity])):
        ev = f", evidence {len(f.evidence)} record(s) ({f.knowledge})" if f.knowledge else ""
        tag = "ACK" if f.ack else f.severity
        how = f"\n        ✓ designed out: {f.ack}" if f.ack else f"\n        → {f.prevention}"
        lines.append(f"[{tag}] {f.clip} {f.code}: {f.title}{ev}{how}")
    high = sum(1 for f in fs if f.severity == "HIGH" and not f.ack)
    lines.append(f"\n{high} HIGH risk(s): design them out before any paid submit.")
    return "\n".join(lines)


def check_file(path: str | Path) -> list[Finding]:
    return check_plan(json.loads(Path(path).read_text()))


def blocking(fs: list[Finding]) -> list[Finding]:
    return [f for f in fs if f.severity == "HIGH" and not f.ack]
