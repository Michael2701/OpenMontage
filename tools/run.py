"""Run one OpenMontage tool from a structured JSON request: the generic, scriptable execution contract.

    python -m tools.run TOOL --inputs FILE.json|- [--unit UNIT] [--stage S] [--skill K] [--attempt N] [--dry-run]
    python -m tools.run --list [--json]                      capability discovery (name, billing, capability, status)
    python -m tools.run --describe TOOL                      input schema, billing, cost hints (JSON)

stdout is always ONE JSON object: {tool, success, data, artifacts, error, cost_usd, duration_seconds,
production_control}. Exit codes: 0 success, 1 tool failure, 2 usage error, 3 refused by production control.
Paid tools pass the production-control boundary like any other route (BaseTool.execute); --unit names the production
unit for controlled projects. Nothing here grants authority.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _registry():
    from tools.tool_registry import registry
    registry.ensure_discovered()
    return registry


def _tool(name: str):
    t = _registry().get(name)
    return type(t)() if t is not None else None


def main(argv: list[str] | None = None) -> int:
    from lib.production_control.guard import billing_class

    ap = argparse.ArgumentParser(prog="python -m tools.run")
    ap.add_argument("tool", nargs="?")
    ap.add_argument("--inputs")
    ap.add_argument("--unit")
    ap.add_argument("--stage")
    ap.add_argument("--skill")
    ap.add_argument("--attempt", type=int)
    ap.add_argument("--project-root")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--describe")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.list:
        reg = _registry()
        rows = [{"tool": n, "billing": billing_class(t), "capability": t.capability, "provider": t.provider,
                 "status": t.get_status().value} for n, t in sorted(reg._tools.items())]
        print(json.dumps(rows, indent=1))
        return 0
    if a.describe:
        t = _tool(a.describe)
        if t is None:
            print(json.dumps({"tool": a.describe, "success": False, "error": f"unknown tool {a.describe!r}"}))
            return 2
        print(json.dumps({"tool": t.name, "billing": billing_class(t), "capability": t.capability,
                          "provider": t.provider, "input_schema": t.input_schema, "side_effects": t.side_effects,
                          "resume_support": getattr(t.resume_support, "value", None)}, indent=1, default=str))
        return 0
    if not a.tool or not a.inputs:
        ap.print_usage(sys.stderr)
        return 2
    try:
        raw = sys.stdin.read() if a.inputs == "-" else Path(a.inputs).read_text(encoding="utf-8")
        inputs: dict[str, Any] = json.loads(raw)
    except (OSError, ValueError) as e:
        print(json.dumps({"tool": a.tool, "success": False, "error": f"cannot read inputs: {e}"}))
        return 2
    if not isinstance(inputs, dict):
        print(json.dumps({"tool": a.tool, "success": False, "error": "inputs must be a JSON object"}))
        return 2
    ctx = {k: v for k, v in (("unit", a.unit), ("stage", a.stage), ("skill", a.skill), ("attempt", a.attempt),
                             ("project_root", a.project_root)) if v is not None}
    if ctx:
        inputs["production"] = {**(inputs.get("production") or {}), **ctx}
    t = _tool(a.tool)
    if t is None:
        print(json.dumps({"tool": a.tool, "success": False, "error": f"unknown tool {a.tool!r}"}))
        return 2
    if a.dry_run:
        print(json.dumps({"tool": t.name, "success": True, "dry_run": t.dry_run(
            {k: v for k, v in inputs.items() if k != "production"})}, default=str))
        return 0
    r = t.execute(inputs)
    pc = (r.data or {}).get("production_control") if isinstance(r.data, dict) else None
    print(json.dumps({"tool": t.name, "success": r.success, "data": r.data, "artifacts": r.artifacts,
                      "error": r.error, "cost_usd": r.cost_usd, "duration_seconds": r.duration_seconds,
                      "production_control": pc}, default=str))
    if r.success:
        return 0
    return 3 if isinstance(pc, dict) and pc.get("allowed") is False else 1


if __name__ == "__main__":
    sys.exit(main())
