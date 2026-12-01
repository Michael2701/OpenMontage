"""CLI: python -m lib.prod_analytics <command>

  sync [--only a,b] [--quiet] [--project SERIES_DIR]   ingest every source (idempotent); --project = that series
                                   folder (series.json), e.g. at the end of a production run outside OpenMontage
  status [UNIT]                    attempts, costs (by basis), time breakdown, metrics
  budget [UNIT]                    budget consumption
  check UNIT RESOURCE AMOUNT [--component C]   pre-submit budget check (exit 2 = not allowed)
  decide --decision ACCEPTED|REJECTED|SUPERSEDED (--natural-key K | --provider P --external-prefix X | --output PATH)
         [--failure-kind quality|technical|policy] --reason OBSERVED [--failure-code CODE] [--hypothesis CAUSE]
  run --op OP [--unit U] [--shot S] [--clip C] [--output P] [--provider P] [--category C] -- CMD ...
  hook                             (Claude Code hook entry point; reads JSON on stdin)
  preflight PLAN                   risk check before paid generation, with the project adapter's rules
                                   (exit 2 = HIGH risk not designed out)
  qc board|flicker|geometry        generic QC gates (qc.py, geometry.py)
  serve [--port N]                 local dashboard (host/port: production_settings.yaml analytics.*)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from . import budget, db, report, sync
from .record import record_op, track


def _print(obj) -> None:
    print(json.dumps(obj, indent=1, default=str, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd_tail: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, cmd_tail = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="python -m lib.prod_analytics")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync"); s.add_argument("--only"); s.add_argument("--quiet", action="store_true")
    s.add_argument("--reingest", help="comma list of sources to re-read from scratch (after a collector change), e.g. kling")
    s.add_argument("--project", help="the series folder to sync (holds series.json and analytics/), whatever series "
                                     "is active; e.g. projects/_series/<id>")
    s = sub.add_parser("status"); s.add_argument("unit", nargs="?")
    s = sub.add_parser("budget"); s.add_argument("unit", nargs="?")
    s = sub.add_parser("check"); s.add_argument("unit"); s.add_argument("resource"); s.add_argument("amount", type=float)
    s.add_argument("--component")
    s = sub.add_parser("decide")
    s.add_argument("--decision", required=True, choices=["ACCEPTED", "REJECTED", "SUPERSEDED"])
    s.add_argument("--natural-key"); s.add_argument("--provider"); s.add_argument("--external-prefix")
    s.add_argument("--output"); s.add_argument("--failure-kind"); s.add_argument("--reason", required=True,
                                                                                help="what was observed (a fact)")
    s.add_argument("--failure-code", help="the cause class (the project's failure-code taxonomy)")
    s.add_argument("--hypothesis", help="what may have caused it (kept apart from the observation)")
    s = sub.add_parser("run")
    for k in ("--op", "--unit", "--shot", "--clip", "--output", "--provider", "--category", "--model"):
        s.add_argument(k)
    s.add_argument("--input", action="append", default=[], help="ROLE=PATH (repeatable), e.g. source_video=/x.mov")
    s = sub.add_parser("report"); s.add_argument("units", nargs="+", help="unit codes, e.g. unit-01 unit-02")
    s.add_argument("--interpretation-file", help="markdown with Claude's reading of the numbers (optional)")
    s = sub.add_parser("bottlenecks"); s.add_argument("units", nargs="*")
    s = sub.add_parser("experiment"); s.add_argument("action", choices=["propose", "status", "list"])
    for k in ("--code", "--title", "--problem", "--stage", "--hypothesis", "--change", "--scope", "--status", "--note",
              "--owner-statement", "--outcome", "--quality"):
        s.add_argument(k)
    s.add_argument("--baseline", nargs="*", default=[]); s.add_argument("--results", nargs="*", default=[])
    s = sub.add_parser("remedy", help="record how a problem was handled")
    s.add_argument("--code", required=True); s.add_argument("--text", required=True, help="the problem")
    s.add_argument("--action", required=True); s.add_argument("--kind", required=True)
    s.add_argument("--problem", action="append", default=[], help="selector kind:value, e.g. kling:AbC123 or output:file.mov")
    s.add_argument("--result", action="append", default=[]); s.add_argument("--outcome", required=True,
                                                                           choices=["solved", "partly", "failed", "pending"])
    s.add_argument("--cost"); s.add_argument("--knowledge")
    s = sub.add_parser("preflight", help="risk check of a clip plan before any paid generation")
    s.add_argument("plan")
    s = sub.add_parser("qc", help="generic QC gates: continuity board, flicker, geometry")
    s.add_argument("kind", choices=["board", "flicker", "geometry"]); s.add_argument("paths", nargs="+")
    s.add_argument("--out"); s.add_argument("--title", default="")
    s.add_argument("--json", help="write the full report here")
    s.add_argument("--mask", help="qc geometry: white = region to ignore (e.g. people)")
    sub.add_parser("hook")
    s = sub.add_parser("fcc", help="FilmCrewCodex professional analytics: a view as JSON, or the retrospective")
    s.add_argument("view", help="overview|skills|routing|workflows|decisions|defects|corrections|reviews|gates|"
                                "autonomy|tokens|economics|versions|retrospective")
    s.add_argument("--project", type=int); s.add_argument("--write", action="store_true",
                                                         help="retrospective: write markdown under analytics/reports/")
    s = sub.add_parser("serve"); s.add_argument("--port", type=int, default=None, help="default: production_settings.yaml analytics.dashboard_port")
    a = ap.parse_args(argv)

    if a.cmd == "fcc":
        from . import api as _api, retro_fcc
        con = db.connect()
        if a.view == "retrospective":
            if a.write:
                from . import series_root
                p = retro_fcc.write(con, series_root.require().analytics_dir / "reports", a.project)
                print(p)
            else:
                print(retro_fcc.markdown(retro_fcc.build(con, a.project)))
            return 0
        out = _api.fcc(con, a.view, a.project)
        if out is None:
            print(f"unknown view {a.view}", file=sys.stderr)
            return 2
        print(json.dumps(out, indent=1, default=str))
        return 0

    if a.cmd == "sync":
        if a.project:
            from . import series_root
            root = Path(a.project).expanduser().resolve()
            if not (root / series_root.SERIES_FILE).is_file():
                print(f"sync --project {root}: no {series_root.SERIES_FILE} there (not a series folder)", file=sys.stderr)
                return 2
            if series_root.CONFIG_ERROR is not None or series_root.SERIES_DIR.resolve() != root:
                # the series is resolved once at import: sync another one in a child process pointed at it
                import os
                from lib.paths import REPO_ROOT
                child = [sys.executable, "-m", "lib.prod_analytics", "sync"] + (["--only", a.only] if a.only else []) \
                    + (["--reingest", a.reingest] if a.reingest else []) + (["--quiet"] if a.quiet else [])
                return subprocess.run(child, cwd=REPO_ROOT, env={**os.environ, "OM_ANALYTICS_SERIES_DIR": str(root)}).returncode
        if a.reingest:
            con = db.connect()
            with db.tx(con):
                for src in a.reingest.split(","):
                    con.execute("DELETE FROM ingest_state WHERE source=?", (src.strip(),))
            con.close()
        try:
            out = sync.run(only=a.only.split(",") if a.only else None)
        except ValueError as exc:
            print(f"sync: {exc}", file=sys.stderr)
            return 2
        if not a.quiet:
            _print(out)
        return 0
    if a.cmd == "status":
        con = db.connect()
        _print({"attempts": report.attempt_stats(con, a.unit), "costs": report.cost_breakdown(con, a.unit),
                "time": report.time_breakdown(con, a.unit), "metrics": report.metrics(con, a.unit),
                "regeneration": report.regeneration(con, a.unit)})
        return 0
    if a.cmd == "budget":
        _print([dict(s.__dict__, remaining=s.remaining) for s in budget.status(db.connect(), a.unit)])
        return 0
    if a.cmd == "check":
        ok, msg = budget.check(a.unit, a.resource, a.amount, a.component)
        print(msg)
        return 0 if ok else 2
    if a.cmd == "decide":
        from datetime import datetime, timezone
        rec = {"decision": a.decision, "failure_kind": a.failure_kind, "reason": a.reason,
               "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        rec.update({k: v for k, v in (("failure_code", a.failure_code), ("hypothesis", a.hypothesis)) if v})
        rec.update({k: v for k, v in (("natural_key", a.natural_key), ("provider", a.provider),
                                       ("external_prefix", a.external_prefix), ("output_path", a.output)) if v})
        from .sources.pipeline import ANALYTICS
        ANALYTICS.mkdir(parents=True, exist_ok=True)
        with (ANALYTICS / "decisions.jsonl").open("a") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _print(sync.run(only=["decisions"]))
        return 0
    if a.cmd == "run":
        if not cmd_tail or not a.op:
            ap.error("run needs --op and a command after --")
        inputs: dict = {}
        for spec in a.input:
            role, _, path = spec.partition("=")
            inputs.setdefault(role, []).append(path)
        with track(a.op, provider=a.provider or "local", category=a.category or "local_compute", unit=a.unit,
                   shot=a.shot, clip=a.clip, output=a.output, model=a.model, inputs=inputs or None,
                   params={"command": cmd_tail}) as op:
            rc = subprocess.call(cmd_tail)
            if rc:
                op["status"], op["failure_kind"], op["error"] = "FAILED", "technical", f"exit code {rc}"
        return rc
    if a.cmd == "report":
        from . import optimize
        interp = open(a.interpretation_file).read() if a.interpretation_file else None
        print(optimize.write_report(db.connect(), a.units, None, interp))
        return 0
    if a.cmd == "bottlenecks":
        from . import optimize
        _print(optimize.bottlenecks(db.connect(), a.units or None))
        return 0
    if a.cmd == "experiment":
        from . import optimize
        con = db.connect()
        if a.action == "propose":
            print(optimize.propose(con, title=a.title, problem=a.problem, stage=a.stage, hypothesis=a.hypothesis,
                                   change=a.change, baseline_units=a.baseline, test_scope=a.scope or ""))
        elif a.action == "status":
            optimize.set_experiment_status(con, a.code, a.status, note=a.note or "", owner_statement=a.owner_statement,
                                           outcome=a.outcome, results_units=a.results or None, quality_eval=a.quality)
        _print([dict(r) for r in con.execute("SELECT code,title,stage,status,outcome,updated_at FROM experiment ORDER BY id")])
        return 0
    if a.cmd == "remedy":
        from datetime import datetime, timezone
        from .sources.pipeline import ANALYTICS
        rec = {"code": a.code, "text": a.text, "action": a.action, "kind": a.kind, "outcome": a.outcome, "cost": a.cost,
               "knowledge": a.knowledge, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "problem": [p.split(":", 1) for p in a.problem], "result": [p.split(":", 1) for p in a.result]}
        with (ANALYTICS / "remediations.jsonl").open("a") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _print(sync.run(only=["remediation_log"]))
        return 0
    if a.cmd == "preflight":
        from . import preflight
        if not preflight.adapter_rules():
            print("no preflight rules: the project adapter defines no PREFLIGHT_RULES")
            return 0
        fs = preflight.check_file(a.plan)
        print(preflight.format_findings(fs))
        return 2 if preflight.blocking(fs) else 0
    if a.cmd == "qc":
        from . import qc
        if a.kind == "board":
            print(qc.continuity_board(a.paths[0], a.paths[1:], a.out or "continuity_board.png", a.title))
            return 0
        if a.kind == "geometry":
            from .geometry import GeometryCheck
            r = GeometryCheck().run(a.paths[0], a.paths[1], mask=a.mask, overlay=a.out)
            _print(r.as_dict())
            return 0 if r.passed else 2
        res = qc.flicker(a.paths[0], a.paths[1], tuple(int(x) for x in a.paths[2].split(",")))
        if a.json:
            Path(a.json).write_text(json.dumps(res, indent=1, default=str, ensure_ascii=False))
        _print(res)
        return 0 if res["pass"] else 2
    if a.cmd == "hook":
        from .sources.claude import hook_main
        try:
            hook_main(json.load(sys.stdin))
        except Exception:
            pass
        return 0
    if a.cmd == "serve":
        from .server import serve
        serve(a.port)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
