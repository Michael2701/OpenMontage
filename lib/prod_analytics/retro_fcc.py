"""Production retrospective from professional telemetry (FCC continuous-improvement loop, docs/FCC_ANALYTICS.md §6).

Production → telemetry → defect/performance analysis → improvement hypothesis → skill/workflow correction →
regression evaluation → new version → production comparison. This module does the analysis step: it lists observed
patterns with their evidence and labels each item 'evidence' (a measured pattern) or 'speculative' (a plausible
hypothesis the numbers do not establish). It never edits a skill; improvements are made, versioned, reviewed and
regression-tested in FilmCrewCodex (fcc-wf-retrospective), never while a scene is being produced.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import report_fcc as R


def _item(area: str, finding: str, evidence: list[str], support: str, discipline: str | None = None,
          skill: str | None = None, cause: str | None = None, proposal: str | None = None,
          expected: str | None = None, regression: str | None = None, evaluation: str | None = None) -> dict:
    return {"area": area, "discipline": discipline, "skill_or_workflow": skill, "finding": finding,
            "evidence": evidence[:12], "support": support, "suspected_cause": cause, "proposed_correction": proposal,
            "expected_improvement": expected, "regression_tests": regression, "evaluation": evaluation}


def build(con, project: int | None = None) -> dict[str, Any]:
    items: list[dict] = []
    d = R.defects(con, project)
    real = [x for x in d.get("items", []) if x["classification"] in R.REAL_DEFECTS]
    for origin, xs in sorted(defaultdict(list, {o: [x for x in real if x["origin_class"] == o] for o in
                                                {x["origin_class"] for x in real}}).items(), key=lambda kv: -len(kv[1])):
        if origin not in ("unknown", "unclassified") and len(xs) >= 2:
            disc = Counter(x["discipline"] for x in xs).most_common(1)[0][0]
            items.append(_item("recurring defects", f"{len(xs)} defects with origin {origin}",
                               [f"{x['fcc_unit']}: {x['title'][:90]} ({x['classification']})" for x in xs], "evidence",
                               discipline=disc, cause="the same production stage produced several defects",
                               proposal="check the owning skill's procedure for this origin before the next scene",
                               evaluation="defects with this origin per scene, next comparable scene"))
    for x in d.get("open", []):
        if x["max_class"] in ("F1", "F2", "F3") or x["detection_stage"] == "author_or_validator":
            items.append(_item("unresolved findings", f"{x['classification']}: {x['title'][:120]}",
                               [f"{x['fcc_unit']} {x['defect_key']} first seen {x['first_detected_at']}"], "evidence",
                               discipline=x["discipline"]))
    c = R.corrections(con, project)
    for x in c.get("corrections", []):
        if x["outcome"] in ("failed", "escalated"):
            items.append(_item("unsuccessful corrections", f"{x['correction_id']}: {x['outcome']}",
                               [f"{x['fcc_unit']}: {x['finding'][:120]}"], "evidence", discipline=x["discipline"]))
    unconf = [x for x in c.get("corrections", []) if x["outcome"] == "unconfirmed"]
    if unconf:
        items.append(_item("corrections without validation evidence",
                           f"{len(unconf)} corrections closed without a recorded revalidation",
                           [f"{x['correction_id']} ({x['fcc_unit']})" for x in unconf], "evidence",
                           cause="the correction record does not cite the check that confirmed it",
                           proposal="fcc-correction-loop: close a correction only with status 'revalidated' and the evidence",
                           expected="every closed correction confirmable", regression="state validator rule",
                           evaluation="share of confirmed outcomes"))
    a = R.autonomy(con, project)
    for x in a.get("avoidable_escalations", []):
        items.append(_item("unnecessary escalations", f"{x['ref'] or x['natural_key']}: {x['summary'][:120]}",
                           [x["classification_rule"]], "evidence", cause="a production question was sent to the owner",
                           proposal="decide it as the director and record it (fcc-authority)",
                           evaluation="avoidable escalations per scene"))
    ro = R.routing(con, project)
    for m in ro.get("observable_missed", []):      # complete executions only (an open window is not a miss)
        wfs = sorted({x["workflow"] for x in ro["executions"] if x["complete"] and m["skill"] in (x["coverage"].get("missing") or [])})
        items.append(_item("routing", f"{m['skill']} required but not invoked ({m['times']}×)", [f"workflow {w}" for w in wfs],
                           "evidence", skill=", ".join(wfs), cause="the workflow step that needs the skill ran without loading it",
                           proposal=f"make the workflow step invoke {m['skill']} explicitly",
                           expected="required coverage 1.0 for the workflow",
                           regression="routing coverage from the hook events of the next run",
                           evaluation="defects in the skill's discipline before/after"))
    rv = R.reviews(con, project)
    quiet = [r for r in rv.get("reviews", []) if not r["blocking_confirmed"] and not r["blocking_unresolved"]
             and r["verdict"] == "PASS"]
    if rv.get("count"):
        items.append(_item("independent review value",
                           f"{rv['with_confirmed_blocking']} of {rv['count']} reviews found a blocking defect whose fix was "
                           f"validated, {rv['with_acted_on_blocking']} more one that was acted on without validation; "
                           f"{len(quiet)} passed with no blocking finding",
                           [f"{r['packet']}: {r['verdict']}, validated {r['blocking_confirmed']}, acted on "
                            f"{r['blocking_acted_on']}, false positive {r['blocking_false_positive']}" for r in rv["reviews"]],
                           "evidence" if rv["count"] >= 3 else "speculative", discipline="review",
                           cause=None, proposal="keep selective review where reviews found confirmed defects; consider "
                                                "deterministic checks for repeated finding types",
                           evaluation="confirmed blocking findings per review and review tokens"))
    g = R.gates(con, project)
    for x in g.get("repeated", []):
        items.append(_item("repeated gate denials", f"{x['gate']} {x['times']}× on {x['unit'] or '(no unit)'}",
                           [f"capability {x['capability'] or '-'}"], "evidence",
                           cause="the same refused operation was attempted again without its precondition"))
    e = R.economics(con, project)
    for u in e.get("units", []):
        if u["rejected_credits"]:
            items.append(_item("expensive failures", f"{u['fcc_unit']}: {u['rejected_credits']} credits on rejected "
                                                     f"or failed attempts", [f"attempts {u['attempts']}"], "evidence"))
    tech = [x for x in c.get("corrections", []) if x["origin"] == "technical-execution"]
    if len(tech) >= 2:
        items.append(_item("missing technical capabilities", f"{len(tech)} corrections were instrument defects",
                           [f"{x['correction_id']}: {x['finding'][:100]}" for x in tech], "evidence",
                           discipline="technical-execution", proposal="schedule an engineering batch with independent review"))
    t = R.tokens(con, project)
    if t.get("available") and t.get("sessions"):
        top = sorted(t["sessions"], key=lambda s: -(s.get("max_context") or 0))[:3]
        items.append(_item("context consumption", "largest context of a single model message, per session",
                           [f"{s['session_id'][:8]}: largest context {s.get('max_context')} tokens; cumulative processed "
                            f"input {s['inp'] + s['cache_read'] + s['cache_write']} over {s['messages']} messages"
                            for s in top], "speculative",
                           cause="large contexts may come from loaded skills, logs or files; not attributed here"))
    unavailable = {k: v["why"] for k, v in {"workflow completion": R.workflows(con, project)["completion"],
                                            "review incremental detection": rv.get("incremental_detection", {})}.items()
                   if isinstance(v, dict) and v.get("available") is False}
    return {"generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "project": project,
            "items": items, "unavailable": unavailable, "overview": R.overview(con, project)}


def markdown(rep: dict) -> str:
    out = [f"# Production retrospective (professional telemetry)\n\nGenerated {rep['generated_at']}. Items marked "
           "*speculative* are hypotheses the numbers do not establish. Nothing here changes a skill; improvements go "
           "through fcc-wf-retrospective with versioning, review and regression tests.\n"]
    by = defaultdict(list)
    for it in rep["items"]:
        by[it["area"]].append(it)
    for area, its in by.items():
        out.append(f"## {area.capitalize()}\n")
        for it in its:
            out.append(f"- **{it['finding']}** — *{it['support']}*" + (f"; discipline {it['discipline']}" if it["discipline"] else ""))
            for ev in it["evidence"]:
                out.append(f"  - {ev}")
            for k in ("suspected_cause", "proposed_correction", "expected_improvement", "regression_tests", "evaluation"):
                if it.get(k):
                    out.append(f"  - {k.replace('_', ' ')}: {it[k]}")
        out.append("")
    if rep["unavailable"]:
        out.append("## Not measurable yet\n")
        out += [f"- {k}: {v}" for k, v in rep["unavailable"].items()]
    return "\n".join(out) + "\n"


def write(con, out_dir: Path, project: int | None = None) -> Path:
    rep = build(con, project)
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"fcc_retrospective_{rep['generated_at'].replace(':', '')}.md"
    p.write_text(markdown(rep), encoding="utf-8")
    con.execute("INSERT OR IGNORE INTO analysis_report (created_at, scope, path, metrics_json, interpreted_by) "
                "VALUES (?,?,?,?,NULL)", (rep["generated_at"], f"fcc:{project or 'all'}", str(p),
                                          json.dumps(rep, default=str)))
    return p
