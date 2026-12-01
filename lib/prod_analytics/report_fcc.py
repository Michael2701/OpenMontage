"""Professional production metrics over the FilmCrewCodex tables (sources/fcc.py) joined with OpenMontage's own
generation, cost and time records. Pure read side. Every metric names its basis; what cannot be measured is returned
as {"available": False, "why": ...} instead of a number (metric definitions: docs/FCC_ANALYTICS.md)."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from itertools import combinations
from typing import Any

UNAVAILABLE = lambda why: {"available": False, "why": why}  # noqa: E731
REAL_DEFECTS = ("confirmed", "acted_on", "suspected", "unresolved")
SESSION_IDLE_S = 3600          # a session with no recorded activity for an hour is treated as ended (routing windows)


def _rows(con, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, args)]


def _pf(project: int | None, alias: str = "") -> tuple[str, tuple]:
    col = f"{alias}." if alias else ""
    return (f" AND {col}fcc_project_id=?", (project,)) if project else ("", ())


def projects(con) -> list[dict]:
    return _rows(con, "SELECT id, root, project_id, director, installed_at, fcc_version FROM fcc_project ORDER BY id")


# --------------------------------------------------------------------------- skills and routing

def _manifest(con, library: str | None) -> dict[str, dict]:
    """Requirements of exactly this library version; an unknown library gives {} (no fallback to another version,
    review A11)."""
    rows = _rows(con, "SELECT * FROM fcc_skill_version WHERE library_sha256=?", (library,)) if library else []
    return {r["skill"]: {**r, "requires": json.loads(r["requires_json"] or "[]")} for r in rows}


def _project_manifest(con, project: int | None) -> dict[str, dict]:
    lib = con.execute("SELECT library_sha256 FROM fcc_project" + (" WHERE id=?" if project else "") +
                      " ORDER BY updated_at DESC LIMIT 1", (project,) if project else ()).fetchone()
    return _manifest(con, lib[0] if lib else None)


def skill_events(con, project: int | None = None) -> list[dict]:
    """Every observed invocation: model-invoked Skill calls and explicit slash-command workflow invocations."""
    f, a = _pf(project)
    return _rows(con, "SELECT event_id, type, ts, session_id, skill, skill_sha256, skill_version, skill_kind, invocation, "
                      "library_sha256, fcc_version, unit_id FROM fcc_event WHERE skill IS NOT NULL AND "
                      "(type='skill.invoked' OR (type='prompt.submitted' AND invocation='explicit')) AND COALESCE(denied, 0)=0" + f +
                 " ORDER BY ts", a)


def skills(con, project: int | None = None) -> dict:
    ev = skill_events(con, project)
    if not ev:
        return {"available": False, "why": "no skill events yet (telemetry starts when FilmCrewCodex is installed)",
                "skills": [], "combinations": []}
    by = defaultdict(lambda: {"invocations": 0, "model": 0, "explicit": 0, "sessions": set(), "versions": set(),
                              "units": set(), "repeated_in_session": 0})
    seen = Counter()
    for e in ev:
        s = by[e["skill"]]
        s["invocations"] += 1
        s["model" if e["invocation"] == "model" else "explicit"] += 1
        s["sessions"].add(e["session_id"])
        if e["skill_sha256"]:
            s["versions"].add(e["skill_sha256"][:12])
        if e["unit_id"]:
            s["units"].add(e["unit_id"])
        seen[(e["session_id"], e["skill"])] += 1
    for (sess, sk), n in seen.items():
        if n > 1:
            by[sk]["repeated_in_session"] += n - 1
    per_session = defaultdict(set)
    for e in ev:
        per_session[e["session_id"]].add(e["skill"])
    combos = Counter(pair for ss in per_session.values() for pair in combinations(sorted(ss), 2))
    man = _project_manifest(con, project)
    available = sorted(k for k in man)
    used = set(by)
    return {"available": True, "basis": "actual (hook events)",
            "skills": sorted(({"skill": k, "kind": (man.get(k) or {}).get("kind"), "invocations": v["invocations"],
                               "model_invoked": v["model"], "explicit": v["explicit"], "sessions": len(v["sessions"]),
                               "versions": sorted(v["versions"]), "units": len(v["units"]),
                               "repeated_in_session": v["repeated_in_session"]} for k, v in by.items()),
                             key=lambda r: -r["invocations"]),
            "never_invoked": [k for k in available if k not in used],
            "combinations": [{"skills": list(p), "sessions": n} for p, n in combos.most_common(20)],
            "note": "An invocation shows the instructions were loaded, not that the knowledge was applied; application "
                    "is evidenced only by decisions, findings and outcomes (see decisions/defects)."}


def routing(con, project: int | None = None) -> dict:
    """Required-skill coverage per workflow execution, against the workflow's declared requirement (fcc-requires)."""
    ev = skill_events(con, project)
    f, a = _pf(project)
    starts = _rows(con, "SELECT session_id, ts, start_source FROM fcc_event WHERE type='session.started'" + f, a)
    compacts = defaultdict(list)
    for s in starts:
        if s["start_source"] == "compact":
            compacts[s["session_id"]].append(s["ts"])
    by_session = defaultdict(list)
    for e in ev:
        by_session[e["session_id"]].append(e)
    # when a session is over: its last recorded activity (events, model messages) is older than SESSION_IDLE (an
    # open session's last window is incomplete, review A4)
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    def last_activity(sess: str) -> str | None:
        r = con.execute("SELECT MAX(t) FROM (SELECT MAX(ts) t FROM fcc_event WHERE session_id=? UNION ALL "
                        "SELECT MAX(ts) FROM claude_usage WHERE session_id=?)", (sess, sess)).fetchone()
        return r[0]
    execs = []
    for sess, items in by_session.items():
        last = last_activity(sess)
        ended = bool(last) and (now - _dt.datetime.fromisoformat(last.replace("Z", "+00:00"))).total_seconds() > SESSION_IDLE_S
        for i, e in enumerate(items):
            if e["skill_kind"] != "workflow":
                continue
            man = _manifest(con, e["library_sha256"])
            req_info = man.get(e["skill"]) or {}
            req = req_info.get("requires") or []
            # the window ends at the next workflow that is not one this workflow requires (a required sub-workflow,
            # e.g. shot-generation → fcc-wf-review, belongs to the window and counts, review A3)
            nxt = next((x["ts"] for x in items[i + 1:] if x["skill_kind"] == "workflow" and x["skill"] != e["skill"]
                        and x["skill"] not in req), None)
            window = [x for x in items[i + 1:] if (nxt is None or x["ts"] < nxt)]
            before = {x["skill"] for x in items[:i]}
            inwin = {x["skill"] for x in window}
            complete = nxt is not None or ended
            if not req_info:
                cov = UNAVAILABLE(f"requirements of library {(e['library_sha256'] or '?')[:12]} were not captured")
            elif req_info.get("requires_mode") == "per-stage":
                stages = [r for r in req if r in inwin]
                cov = {"mode": "per-stage", "stage_workflows_invoked": stages,
                       "note": "stage workflows are required when their stage is entered; stages not reached are not misses"}
            else:
                missing = [r for r in req if r not in inwin and r not in before]
                cov = {"mode": "all", "required": req, "invoked_in_window": [r for r in req if r in inwin],
                       "loaded_earlier_in_session": [r for r in req if r in before and r not in inwin],
                       "missing": missing, "coverage": round(1 - len(missing) / len(req), 3) if req else 1.0,
                       "not_required_invoked": sorted(s for s in inwin if s not in req and (man.get(s) or {}).get("kind") != "workflow")}
            execs.append({"session_id": sess, "workflow": e["skill"], "ts": e["ts"], "invocation": e["invocation"],
                          "window_end": nxt or (last if ended else None), "complete": complete,
                          "compaction_in_window": any(c > e["ts"] and (nxt is None or c < nxt) for c in compacts.get(sess, [])),
                          "coverage": cov})
    measurable = [x for x in execs if x["coverage"].get("mode") == "all" and x["complete"]]
    total_req = sum(len(x["coverage"]["required"]) for x in measurable)
    total_miss = sum(len(x["coverage"]["missing"]) for x in measurable)
    missed = Counter(s for x in measurable for s in x["coverage"]["missing"])
    return {"available": bool(execs), "basis": "deterministic (declared workflow requirements vs hook events)",
            "executions": execs,
            "required_coverage": round(1 - total_miss / total_req, 3) if total_req else None,
            "observable_missed": [{"skill": k, "times": v} for k, v in missed.most_common()],
            "free_form_sessions": len([s for s, it in by_session.items() if not any(x["skill_kind"] == "workflow" for x in it)]),
            "incomplete_executions": len([x for x in execs if not x["complete"]]),
            "note": "Free-form requests have no declared requirement: no routing accuracy is computed for them."}


def workflows(con, project: int | None = None) -> dict:
    r = routing(con, project)
    by = defaultdict(lambda: {"executions": 0, "sessions": set(), "spanning_compaction": 0, "explicit": 0})
    for x in r["executions"]:
        w = by[x["workflow"]]
        w["executions"] += 1
        w["sessions"].add(x["session_id"])
        w["spanning_compaction"] += int(x["compaction_in_window"])
        w["explicit"] += int(x["invocation"] == "explicit")
    return {"available": bool(by), "workflows": [{"workflow": k, "executions": v["executions"], "sessions": len(v["sessions"]),
                                                  "explicit": v["explicit"], "spanning_compaction": v["spanning_compaction"]}
                                                 for k, v in sorted(by.items())],
            "completion": UNAVAILABLE("workflows emit no completion event; completion is judged from the stage's "
                                      "records (state, reviews, gates)"),
            "stage_time": UNAVAILABLE("stage boundaries are not emitted; session and tool time are in the time breakdown")}


# --------------------------------------------------------------------------- decisions, defects, corrections

def decisions(con, project: int | None = None) -> dict:
    f, a = _pf(project)
    rows = _rows(con, "SELECT * FROM fcc_decision WHERE 1=1" + f + " ORDER BY decided_on", a)
    return {"available": bool(rows), "basis": "recorded (production state decisions_applied)", "count": len(rows),
            "by_discipline": dict(Counter(r["discipline"] or "unrecorded" for r in rows)),
            "revisions": sum(1 for r in rows if r["supersedes"]),
            "fully_recorded": sum(1 for r in rows if r["has_alternatives"] and r["has_evidence"] and r["has_rationale"]),
            "with_skills": sum(1 for r in rows if r["skills"]), "decisions": rows}


def origin_class(origin: str | None) -> str:
    """Corrections use the defect-origin taxonomy; reviewers often write free text in `origin=`. Map free text to the
    taxonomy only when it names a taxonomy term; otherwise 'unclassified' (no guessing)."""
    from .sources.fcc import ORIGIN_DISCIPLINE
    o = (origin or "").strip().lower()
    if not o:
        return "unknown"
    if o in ORIGIN_DISCIPLINE:
        return o
    for k in sorted(ORIGIN_DISCIPLINE, key=len, reverse=True):
        if k in o or k.replace("-", " ") in o:
            return k
    return "unclassified"


def defects(con, project: int | None = None) -> dict:
    f, a = _pf(project)
    rows = _rows(con, "SELECT * FROM fcc_defect WHERE 1=1" + f + " ORDER BY COALESCE(max_class, 'F0'), first_detected_at", a)
    for r in rows:
        r["origin_class"] = origin_class(r["origin"])
    real = [r for r in rows if r["classification"] in REAL_DEFECTS]
    from .sources.fcc import first_paid
    no_paid = [r for r in real if r["detected_before_paid"] is None and not first_paid(con, r["fcc_unit"])]
    return {"available": bool(rows), "basis": "derived (review findings deduplicated by item + rule; corrections)",
            "total_items": len(rows), "by_classification": dict(Counter(r["classification"] for r in rows)),
            "by_discipline": dict(Counter(r["discipline"] or "unknown" for r in real)),
            "by_origin": dict(Counter(r["origin_class"] for r in real)),
            "by_detection_stage": dict(Counter(r["detection_stage"] for r in real)),
            "by_class": dict(Counter(r["max_class"] or "correction" for r in real)),
            "detected_before_paid": {"before": sum(1 for r in real if r["detected_before_paid"] == 1),
                                     "after": sum(1 for r in real if r["detected_before_paid"] == 0),
                                     "no_paid_attempt_yet": len(no_paid),
                                     "unknown": sum(1 for r in real if r["detected_before_paid"] is None) - len(no_paid),
                                     "note": "vs the first real paid attempt of the same plan; a plan with no paid "
                                             "attempt yet is not counted as prevention; prevented spend is not estimated"},
            "repeated": [r for r in rows if r["n_detections"] > 1],
            "open": [r for r in real if r["classification"] in ("suspected", "unresolved")],
            "classification_note": "confirmed = resolution validated (revalidated correction or a later passing review); "
                                   "acted_on = addressed without validation evidence",
            "items": rows}


def corrections(con, project: int | None = None) -> dict:
    f, a = _pf(project)
    rows = _rows(con, "SELECT * FROM fcc_correction WHERE 1=1" + f, a)
    closed = [r for r in rows if r["outcome"] in ("confirmed", "unconfirmed", "failed", "no_defect")]
    conf = [r for r in rows if r["outcome"] == "confirmed"]
    first = [r for r in conf if r["attempts"] == 1]
    known_attempts = [r for r in conf if r["attempts"]]
    return {"available": bool(rows), "basis": "recorded status + derived outcome (success needs validation evidence)",
            "count": len(rows), "by_outcome": dict(Counter(r["outcome"] for r in rows)),
            "by_origin": dict(Counter(r["origin"] for r in rows)),
            "confirmed_rate": round(len(conf) / len([r for r in closed if r["outcome"] != "no_defect"]), 3)
            if [r for r in closed if r["outcome"] != "no_defect"] else None,
            "first_attempt_success": (round(len(first) / len(known_attempts), 3) if known_attempts else
                                      UNAVAILABLE("attempt counts are not recorded in these corrections")),
            "corrections": rows}


# --------------------------------------------------------------------------- reviews, gates, autonomy

def reviews(con, project: int | None = None) -> dict:
    f, a = _pf(project, "r")
    rows = _rows(con, "SELECT r.* FROM fcc_review r WHERE 1=1" + f + " ORDER BY captured_at", a)
    out = []
    for r in rows:
        fs = _rows(con, "SELECT f.class, d.classification FROM fcc_finding f LEFT JOIN fcc_defect d ON "
                        "d.defect_key=f.defect_key WHERE f.review_key=?", (r["natural_key"],))
        cls = Counter(x["class"] for x in fs)
        out.append({**{k: r[k] for k in ("packet", "fcc_unit", "captured_at", "verdict", "blocking", "duration_s", "duration_basis",
                                         "tokens_in", "tokens_out", "tokens_basis", "in_ledger")},
                    "dimensions": json.loads(r["dimensions_json"] or "{}"), "findings": dict(cls),
                    "blocking_confirmed": sum(1 for x in fs if x["class"] in ("F1", "F2", "F3") and x["classification"] == "confirmed"),
                    "blocking_acted_on": sum(1 for x in fs if x["class"] in ("F1", "F2", "F3") and x["classification"] == "acted_on"),
                    "blocking_false_positive": sum(1 for x in fs if x["classification"] == "false_positive"),
                    "blocking_unresolved": sum(1 for x in fs if x["class"] in ("F1", "F2", "F3") and
                                               x["classification"] in ("suspected", "unresolved"))})
    n = len(out)
    blocking = sum(r["blocking_confirmed"] + r["blocking_acted_on"] + r["blocking_false_positive"] + r["blocking_unresolved"]
                   for r in out)
    fp = sum(r["blocking_false_positive"] for r in out)
    return {"available": bool(out), "basis": "recorded reviews + derived defect outcome", "count": n,
            "verdicts": dict(Counter(r["verdict"] for r in out)),
            "with_confirmed_blocking": sum(1 for r in out if r["blocking_confirmed"]),
            "with_acted_on_blocking": sum(1 for r in out if r["blocking_acted_on"] and not r["blocking_confirmed"]),
            "false_positive_rate": round(fp / blocking, 3) if blocking else None,
            "false_positive_note": "only where a correction recorded 'no defect' (ground truth); suspected findings "
                                   "are neither confirmed nor false",
            "duration_s": sum(r["duration_s"] or 0 for r in out) or None,
            "tokens": {"input": sum(r["tokens_in"] or 0 for r in out) or None,
                       "output": sum(r["tokens_out"] or 0 for r in out) or None,
                       "linked_reviews": sum(1 for r in out if r["tokens_basis"])},
            "incremental_detection": UNAVAILABLE("author-side detection times are not recorded, so findings the author "
                                                 "already had cannot be separated from new ones"),
            "reviews": out}


def gates(con, project: int | None = None) -> dict:
    f, a = _pf(project)
    rows = _rows(con, "SELECT * FROM fcc_gate WHERE 1=1" + f + " ORDER BY at", a)
    denied = [r for r in rows if not r["allowed"]]
    resumed = []
    for d in denied:
        later = next((r for r in rows if r["allowed"] and r["capability"] == d["capability"] and r["fcc_unit"] == d["fcc_unit"]
                      and r["at"] > d["at"]), None)
        if later:
            resumed.append({"gate": d["gate"], "unit": d["fcc_unit"], "denied_at": d["at"], "allowed_at": later["at"]})
    # a repetition claim needs the same operation: same unit and capability (review A12); denials without them are
    # counted by input only, with no causal reading
    rep = Counter((d["gate"], d["fcc_unit"], d["capability"]) for d in denied if d["fcc_unit"] and d["capability"])
    f2, a2 = _pf(project)
    prot = _rows(con, "SELECT gate, tool, COUNT(*) n FROM fcc_event WHERE type='gate.denied'" + f2 + " GROUP BY gate, tool", a2)
    return {"available": bool(rows) or bool(prot), "basis": "recorded (FCC gate log; denial events)",
            "decisions": len(rows), "denied": len(denied), "by_category": dict(Counter(r["category"] for r in rows)),
            "by_gate": dict(Counter(r["gate"] for r in denied)),
            "repeated": [{"gate": g, "unit": u, "capability": c, "times": n} for (g, u, c), n in rep.items() if n > 1],
            "resumed_after_correction": resumed, "all_denials_by_hook": prot,
            "note": "A passed authorization gate is not evidence of artistic quality."}


def autonomy(con, project: int | None = None) -> dict:
    f, a = _pf(project)
    rows = _rows(con, "SELECT * FROM fcc_intervention WHERE 1=1" + f + " ORDER BY at", a)
    dec = con.execute("SELECT COUNT(*) FROM fcc_decision WHERE 1=1" + f, a).fetchone()[0]
    avoid = [r for r in rows if r["classification"] == "avoidable"]
    # turns Claude Code injects itself (finished background tasks, reminders) are not the owner
    prompts = con.execute("SELECT COUNT(*) FROM fcc_event WHERE type='prompt.submitted' AND "
                          "COALESCE(json_extract(payload_json, '$.origin'), 'owner') != 'system'" + f, a).fetchone()[0]
    sess = [r[0] for r in con.execute("SELECT DISTINCT session_id FROM fcc_event WHERE session_id IS NOT NULL" + f, a)]
    wait = None
    if sess:
        ph = ",".join("?" * len(sess))
        wait = con.execute(f"SELECT SUM(duration_s) FROM activity WHERE category='owner_wait' AND session_id IN ({ph})",
                           sess).fetchone()[0]
    return {"available": bool(rows) or bool(dec), "basis": "recorded records + documented classification rules",
            "interventions": len(rows), "by_kind": dict(Counter(r["kind"] for r in rows)),
            "by_classification": dict(Counter(r["classification"] for r in rows)),
            "by_reason": dict(Counter(r["reason"] for r in rows)),
            "avoidable_escalations": avoid, "owner_prompts": prompts,
            "owner_wait_s": wait, "owner_wait_basis": "approximate (gap between turns, transcripts)" if wait else None,
            "routine_decisions_autonomous": ({"value": round(dec / (dec + len(avoid)), 3), "decisions": dec,
                                              "avoidable_escalations": len(avoid),
                                              "basis": "of recorded decision points only; unrecorded routine choices "
                                                       "are not counted"} if dec or avoid else
                                             UNAVAILABLE("no recorded decisions or escalations")),
            "items": rows}


# --------------------------------------------------------------------------- tokens, economics, versions

def tokens(con, project: int | None = None) -> dict:
    f, a = _pf(project)
    sess = [r[0] for r in con.execute("SELECT DISTINCT session_id FROM fcc_event WHERE session_id IS NOT NULL" + f, a)]
    if not sess:
        return UNAVAILABLE("no FilmCrewCodex sessions observed")
    ph = ",".join("?" * len(sess))
    tot = "SUM(COALESCE(input_tokens,0)) inp, SUM(COALESCE(cache_read_tokens,0)) cache_read, " \
          "SUM(COALESCE(cache_creation_tokens,0)) cache_write, SUM(COALESCE(output_tokens,0)) out, COUNT(*) messages"
    main = _rows(con, f"SELECT session_id, model, {tot}, MAX(COALESCE(input_tokens,0)+COALESCE(cache_read_tokens,0)+"
                      f"COALESCE(cache_creation_tokens,0)) max_context FROM claude_usage WHERE agent_file IS NULL AND "
                      f"session_id IN ({ph}) GROUP BY session_id, model", tuple(sess))
    sub = _rows(con, f"SELECT session_id, agent_file, model, {tot} FROM claude_usage WHERE agent_file IS NOT NULL AND "
                     f"session_id IN ({ph}) GROUP BY session_id, agent_file, model", tuple(sess))
    by_skill = _rows(con, f"SELECT COALESCE(attribution_skill,'(none)') skill, {tot} FROM claude_usage WHERE session_id IN "
                          f"({ph}) GROUP BY 1 ORDER BY out DESC", tuple(sess))
    no_usage = [s for s in sess if not any(m["session_id"] == s for m in main)]
    price = con.execute("SELECT COUNT(*) FROM pricing WHERE provider='anthropic'").fetchone()[0]
    return {"available": True, "basis": "actual per-message usage (transcripts; one row per message id)",
            "sessions": main, "subagents": sub, "by_attributed_skill": by_skill,
            "attribution_note": "Claude Code attributes each message to the skill active at the time; several skills "
                                "share one context, so this is an attribution, not exclusive use",
            "sessions_without_usage": no_usage,
            "api_equivalent_cost": UNAVAILABLE("no Anthropic pricing rows in the pricing table") if not price else
            {"note": "API-equivalent estimate, not an invoice (subscription usage)"}}


def economics(con, project: int | None = None) -> dict:
    """Generation spend per FCC unit from OpenMontage's own accounting (attempt + charge), never a second ledger."""
    f, a = _pf(project)
    units = {}
    for t in ("fcc_decision", "fcc_correction", "fcc_review", "fcc_gate", "fcc_defect"):
        for r in con.execute(f"SELECT DISTINCT fcc_unit, unit_id, clip FROM {t} WHERE fcc_unit IS NOT NULL AND clip IS NOT NULL" + f, a):
            units[r[0]] = (r[1], r[2])
    out = []
    from .sources.fcc import SIMULATED_ATTEMPT, clip_aliases, unit_id_of
    # paid attempts in the FCC project's parts count even without an FCC record for the plan (e.g. simulated or
    # pre-telemetry work): the adapter names the clip aliases of a plan ('p02-001.2' for plan 001.2 of part
    # 'u01_p02'); a prefix alias is read off a probe plan id.
    segs = {(fu.split("/")[0], uid) for fu, (uid, _c) in units.items() if "/" in fu}
    probe = "PLAN"
    for seg, uid in segs:
        for prefix in sorted({a[:-len(probe)] for a in clip_aliases(f"{seg}/{probe}") if a.endswith(probe) and a != probe}):
            for (clip,) in con.execute("SELECT DISTINCT clip FROM attempt WHERE unit_id=? AND clip LIKE ?", (uid, prefix + "%")):
                units.setdefault(f"{seg}/{clip[len(prefix):]}", (uid, clip))
    for fu, (uid, clip) in sorted(units.items()):
        clips = clip_aliases(fu) or [clip]
        uid = unit_id_of(con, fu) or uid
        allat = _rows(con, "SELECT a.id, a.status, a.op_type, a.historical, a.started_at, "
                           f"{SIMULATED_ATTEMPT} simulated, "
                           "(SELECT amount FROM charge WHERE attempt_id=a.id AND resource='kling_credits') credits, "
                           "(SELECT basis FROM charge WHERE attempt_id=a.id AND resource='kling_credits') basis "
                           f"FROM attempt a WHERE a.unit_id=? AND a.clip IN ({','.join('?' * len(clips))})", (uid, *clips))
        sim = [x for x in allat if x["simulated"]]
        at = [x for x in allat if not x["simulated"]]          # simulated (fake-provider) attempts are reported apart
        vid = [x for x in at if x["op_type"] == "video"]
        acc = [x for x in vid if x["status"] == "ACCEPTED"]
        rej = [x for x in at if x["status"] in ("REJECTED", "FAILED")]
        unknown = [x for x in at if x["credits"] is None or x["basis"] == "unknown"]
        cred = sum(x["credits"] for x in at if x["credits"] is not None)
        out.append({"fcc_unit": fu, "attempts": len(at), "video_attempts": len(vid), "accepted_clips": len(acc),
                    "credits": cred if at else None, "credits_unknown_attempts": len(unknown),
                    "credits_basis": sorted({x["basis"] for x in at if x["basis"]}),
                    "rejected_credits": sum(x["credits"] or 0 for x in rej),
                    "credits_per_accepted_clip": round(cred / len(acc), 2) if acc and not unknown else None,
                    "simulated_attempts": len(sim), "simulated_credits": sum(x["credits"] or 0 for x in sim),
                    "decisions": con.execute("SELECT COUNT(*) FROM fcc_decision WHERE fcc_unit=?", (fu,)).fetchone()[0],
                    "defects_open": con.execute("SELECT COUNT(*) FROM fcc_defect WHERE fcc_unit=? AND classification IN "
                                                "('suspected','unresolved')", (fu,)).fetchone()[0],
                    "defects_before_paid": con.execute("SELECT COUNT(*) FROM fcc_defect WHERE fcc_unit=? AND "
                                                       "detected_before_paid=1 AND classification IN "
                                                       "('confirmed','acted_on','suspected','unresolved')", (fu,)).fetchone()[0]})
    return {"available": bool(out), "basis": "OpenMontage accounting (charge basis per row)", "units": out,
            "baseline": baseline(con, project)}


def baseline(con, project: int | None = None) -> dict:
    """Video attempts per accepted clip and credits before FilmCrewCodex vs since (same unit/clip scheme)."""
    from .sources.fcc import SIMULATED_ATTEMPT
    row = con.execute("SELECT installed_at, installed_at_basis FROM fcc_project" + (" WHERE id=?" if project else "") +
                      " ORDER BY installed_at LIMIT 1", (project,) if project else ()).fetchone()
    if not row or not row[0]:
        return UNAVAILABLE("FilmCrewCodex install time unknown")
    p = row[0]
    def span(cond: str) -> dict:
        r = con.execute("SELECT COUNT(*), SUM(CASE WHEN status='ACCEPTED' THEN 1 ELSE 0 END), "
                        "SUM((SELECT amount FROM charge WHERE attempt_id=a.id AND resource='kling_credits')), "
                        "SUM(CASE WHEN status IN ('REJECTED','FAILED') THEN (SELECT amount FROM charge WHERE "
                        "attempt_id=a.id AND resource='kling_credits') ELSE 0 END), "
                        "SUM(CASE WHEN (SELECT amount FROM charge WHERE attempt_id=a.id AND resource='kling_credits') IS NULL "
                        "THEN 1 ELSE 0 END) FROM attempt a WHERE op_type='video' AND NOT " + SIMULATED_ATTEMPT + " AND "
                        + cond, (p,)).fetchone()
        n, acc, cred, rej, unk = r[0], r[1] or 0, r[2], r[3] or 0, r[4] or 0
        return {"video_attempts": n, "accepted": acc, "attempts_per_accepted": round(n / acc, 2) if acc else None,
                "credits": cred, "credits_unknown_attempts": unk, "rejected_credits": rej,
                "credits_per_accepted": round(cred / acc, 1) if acc and cred is not None and not unk else None}
    return {"installed_at": p, "installed_at_basis": row[1], "simulated_attempts": "excluded",
            "before_fcc": span("COALESCE(started_at, finished_at) < ?"),
            "since_fcc": span("COALESCE(started_at, finished_at) >= ?"),
            "note": "historical and current conditions differ (scenes, models, references); a comparison, not a causal claim"}


def versions(con, project: int | None = None) -> dict:
    """Per library version: sessions, skill invocations, denials, and decisions/defects attributed by time. A moment
    belongs to the version of the latest session started before it (versions may alternate). Decisions carry a date
    only: attributed when every session of that day ran one version, else unattributed. Defects without a detection
    time (author-found) are left out (review A10)."""
    f, a = _pf(project)
    starts = _rows(con, "SELECT session_id, ts, library_sha256, fcc_version FROM fcc_event WHERE type='session.started'"
                        + f + " ORDER BY ts", a)
    if not starts:
        return UNAVAILABLE("no session events")
    def version_at(t: str) -> tuple | None:
        cur = None
        for s0 in starts:
            if s0["ts"] <= t:
                cur = (s0["library_sha256"], s0["fcc_version"])
            else:
                break
        return cur
    by = defaultdict(lambda: {"sessions": 0, "skill_invocations": 0, "gate_denials": 0, "decisions": 0,
                              "defects_detected": 0, "first": None, "last": None})
    seen_sessions = set()
    for s0 in starts:
        k = (s0["library_sha256"], s0["fcc_version"])
        v = by[k]
        if s0["session_id"] not in seen_sessions:
            v["sessions"] += 1
            seen_sessions.add(s0["session_id"])
        v["first"] = v["first"] or s0["ts"]
        v["last"] = s0["ts"]
    for e in _rows(con, "SELECT type, ts FROM fcc_event WHERE type IN ('skill.invoked','gate.denied')" + f, a):
        k = version_at(e["ts"])
        if k:
            by[k]["skill_invocations" if e["type"] == "skill.invoked" else "gate_denials"] += 1
    day_versions = defaultdict(set)
    for s0 in starts:
        day_versions[s0["ts"][:10]].add((s0["library_sha256"], s0["fcc_version"]))
    unattributed = 0
    for d in _rows(con, "SELECT decided_on FROM fcc_decision WHERE decided_on IS NOT NULL" + f, a):
        vs = day_versions.get(str(d["decided_on"])[:10])
        if vs and len(vs) == 1:
            by[next(iter(vs))]["decisions"] += 1
        else:
            unattributed += 1
    for d in _rows(con, "SELECT first_detected_at FROM fcc_defect WHERE first_detected_at IS NOT NULL AND classification IN "
                        "('confirmed','acted_on','suspected','unresolved')" + f, a):
        k = version_at(d["first_detected_at"])
        if k:
            by[k]["defects_detected"] += 1
    out = [{"library_sha256": (k[0] or "")[:12], "fcc_version": k[1], **v} for k, v in by.items()]
    return {"available": True, "versions": out, "decisions_unattributed": unattributed,
            "note": "Differences between versions are not attributed to skill changes without comparable scenes."}


def overview(con, project: int | None = None) -> dict:
    d, c, r, g, au = defects(con, project), corrections(con, project), reviews(con, project), gates(con, project), autonomy(con, project)
    sk, ro = skills(con, project), routing(con, project)
    issues = con.execute("SELECT COUNT(*) FROM fcc_ingest_issue").fetchone()[0]
    return {"projects": projects(con),
            "skills": {"invocations": sum(s["invocations"] for s in sk["skills"]), "distinct": len(sk["skills"])},
            "routing": {"required_coverage": ro.get("required_coverage"), "missed": ro.get("observable_missed", [])[:5]},
            "decisions": decisions(con, project)["count"], "defects": d.get("by_classification", {}),
            "detected_before_paid": d.get("detected_before_paid"), "corrections": c.get("by_outcome", {}),
            "reviews": {"count": r["count"], "verdicts": r.get("verdicts", {})},
            "gates": {"decisions": g["decisions"], "denied": g["denied"]},
            "interventions": au.get("by_classification", {}), "ingest_issues": issues}
