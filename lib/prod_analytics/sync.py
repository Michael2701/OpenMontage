"""Run every collector in dependency order. Safe to run any number of times, concurrently or after a crash."""
from __future__ import annotations

import fcntl
import sys
import time
from pathlib import Path

from . import adapter, control, db, knowledge, seed
from .sources import claude, fcc, pipeline, reaper

ORDER = [
    ("tool_events", pipeline.collect_tool_events),
    ("kling", pipeline.collect_kling),
    ("sidecars", pipeline.collect_sidecars),
    ("registry", pipeline.collect_registry),
    ("ops", pipeline.collect_ops),
    ("decisions", pipeline.collect_decisions),
    ("control", control.collect),                 # signed budgets + the control store's spend
    ("acceptance", pipeline.derive_acceptance),
    ("claude_transcripts", claude.collect_transcripts),
    ("claude_hooks", claude.collect_hooks),
    ("claude_usage", claude.collect_usage),
    ("fcc", fcc.collect),                         # after attempts/usage: FCC records correlate with them
    ("knowledge", knowledge.seed),
    ("remediation_log", knowledge.collect_remediation_log),
    ("sidecar_dedupe", pipeline.dedupe_sidecars),
    ("reaper", reaper.reap),                      # last: close operations that will never report their end
]


LEGACY = ("kling_ledger", "fal", "plan", "clip_picks")     # removed / moved to a project adapter


def run(path: str | None = None, only: list[str] | None = None) -> dict[str, object]:
    con = db.connect(path)
    lock = Path(str(db.db_path() if not path else path) + ".sync.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX)  # one sync at a time; others wait
    try:
        seed.seed(con)
        out: dict[str, object] = {}
        steps = list(ORDER)
        try:
            extra = adapter.collectors()
        except Exception as exc:  # noqa: BLE001 - a broken adapter is reported, the generic sources still run
            extra = []
            out["adapter"] = f"ERROR {type(exc).__name__}: {exc}"
            pipeline.notify({"kind": "collector_error", "collector": "adapter", "error": out["adapter"][:400]})
        # project-only sources run after the generic ingest, before decisions and acceptance
        at = next(i for i, (n, _f) in enumerate(steps) if n == "decisions")
        steps[at:at] = [(f"adapter:{getattr(fn, '__name__', 'collector')}", fn) for fn in extra]
        if only:
            valid = [n for n, _f in steps]
            unknown = [n for n in only if n not in valid]
            if unknown:
                legacy = [n for n in unknown if n in LEGACY]
                raise ValueError(f"unknown collector(s) {unknown}; valid: {valid}" +
                                 (f"; {legacy} were removed with the season-1 legacy readers" if legacy else ""))
        for name, fn in steps:
            if only and name not in only:
                continue
            t0 = time.monotonic()
            try:
                out[name] = fn(con)
            except Exception as exc:  # one broken source must not block the others — but it is never silent
                out[name] = f"ERROR {type(exc).__name__}: {exc}"
                pipeline.notify({"kind": "collector_error", "collector": name, "error": out[name][:400]})
                print(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} sync collector {name}: {out[name]}", file=sys.stderr)
            out[name + "_s"] = round(time.monotonic() - t0, 2)
        return out
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        con.close()
