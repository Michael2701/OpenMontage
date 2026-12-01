"""Continuous optimization: bottlenecks, rejection reasons, trends, experiments, knowledge base, reports.

COLLECT → ANALYZE → IDENTIFY BOTTLENECKS → PROPOSE → APPROVE (owner) → IMPLEMENT → MEASURE → KEEP / REVERT.
Everything here reads measured records. Nothing changes production by itself; experiment status APPROVED and
beyond requires the owner's own words. Docs: docs/production/archive_v1/CONTINUOUS_OPTIMIZATION.md.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import db, report

MIN_SAMPLE = 3  # accepted outputs needed before a group is treated as a finding


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _where(units: list[str] | None, alias: str = "a") -> tuple[str, list]:
    if not units:
        return "", []
    return (f" AND {alias}.unit_id IN (SELECT id FROM unit WHERE code IN ({','.join('?' * len(units))}))", list(units))


# ------------------------------------------------------------------ analysis

def bottlenecks(con, units: list[str] | None = None) -> list[dict]:
    """Per production stage (op_type × provider): cost per resource, time, retries, rejection rate, waste."""
    w, args = _where(units)
    rows = con.execute(
        "SELECT a.op_type, a.provider, COUNT(*) n, SUM(a.status IN ('ACCEPTED','SUPERSEDED')) acc, "
        "SUM(a.status='REJECTED') rej, SUM(a.status='FAILED') fail, COUNT(DISTINCT CASE WHEN a.status='ACCEPTED' "
        "THEN COALESCE(a.clip, a.output_path) END) acc_outputs, ROUND(SUM(a.duration_s)) secs, "
        "ROUND(SUM((SELECT amount FROM charge c WHERE c.attempt_id=a.id AND c.resource='kling_credits')),1) credits, "
        "ROUND(SUM((SELECT amount FROM charge c WHERE c.attempt_id=a.id AND c.resource='usd')),2) usd, "
        "ROUND(SUM(CASE WHEN a.status IN ('REJECTED','FAILED') THEN (SELECT amount FROM charge c WHERE c.attempt_id=a.id "
        "AND c.resource='kling_credits') END),1) waste_credits, "
        "ROUND(SUM(CASE WHEN a.status IN ('REJECTED','FAILED') THEN a.duration_s END)) waste_secs "
        f"FROM attempt a WHERE a.op_type <> 'reference_image'{w} GROUP BY a.op_type, a.provider", args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        decided = (d["acc"] or 0) + (d["rej"] or 0)
        d["rejection_rate"] = round((d["rej"] or 0) / decided, 3) if decided else None
        d["attempts_per_accepted"] = round(d["n"] / d["acc_outputs"], 2) if d["acc_outputs"] else None
        # retries only mean something where accept/reject decisions are recorded for the stage
        d["retries"] = d["n"] - (d["acc_outputs"] or 0) if decided else None
        d["enough_data"] = (d["acc_outputs"] or 0) >= MIN_SAMPLE
        out.append(d)
    return sorted(out, key=lambda d: ((d["credits"] or 0) * 1000 + (d["usd"] or 0) * 100 + (d["secs"] or 0) / 60), reverse=True)


def first_attempt_rate(con, units: list[str] | None = None) -> dict:
    """Share of video clips whose first attempt was accepted (later superseded counts as accepted)."""
    w, args = _where(units)
    rows = con.execute(f"SELECT a.unit_id, a.clip, MIN(a.attempt_no) first, "
                       f"MAX(CASE WHEN a.attempt_no=1 AND a.status IN ('ACCEPTED','SUPERSEDED') THEN 1 ELSE 0 END) ok "
                       f"FROM attempt a WHERE a.op_type='video' AND a.clip IS NOT NULL AND a.status <> 'FAILED'{w} "
                       f"GROUP BY a.unit_id, a.clip", args).fetchall()
    n = len(rows)
    ok = sum(r["ok"] for r in rows)
    return {"clips": n, "first_attempt_accepted": ok, "rate": round(ok / n, 3) if n else None}


def rejection_reasons(con, units: list[str] | None = None) -> list[dict]:
    w, args = _where(units)
    rows = con.execute(
        "SELECT a.natural_key, a.op_type, a.failure_kind, a.rejection_reason, a.clip, a.status, "
        "(SELECT amount FROM charge c WHERE c.attempt_id=a.id AND c.resource='kling_credits') credits, "
        "(SELECT amount FROM charge c WHERE c.attempt_id=a.id AND c.resource='usd') usd "
        f"FROM attempt a WHERE a.status IN ('REJECTED','FAILED','SUPERSEDED') AND a.rejection_reason IS NOT NULL"
        f"{w} AND a.op_type <> 'reference_image' ORDER BY a.op_type, a.clip", args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["remedies"] = [dict(x) for x in con.execute(
            "SELECT natural_key code, action, action_kind, outcome FROM remediation WHERE problem_attempts LIKE ? ORDER BY natural_key",
            ('%"' + r["natural_key"] + '"%',))]
        out.append(d)
    return out


def trends(con, season: int = 1) -> list[dict]:
    """Per episode/segment unit: the trend metrics (None where the inputs do not exist yet)."""
    out = []
    for u in report.unit_pivot(con, season):
        if not u["attempts"] or u["kind"] == "library":
            continue
        m = report.metrics(con, u["code"])
        lip = con.execute("SELECT SUM(status='REJECTED'), SUM(status IN ('ACCEPTED','REJECTED','SUPERSEDED')) FROM attempt "
                          "WHERE op_type='lipsync' AND unit_id=(SELECT id FROM unit WHERE code=?)", (u["code"],)).fetchone()
        minutes = (u["final_s"] or 0) / 60
        out.append({"unit": u["code"], "kind": u["kind"], "final_minutes": round(minutes, 2) if minutes else None,
                    "credits": u["credits"], "usd": u["usd"],
                    "credits_per_finished_minute": round(u["credits"] / minutes, 1) if minutes and u["credits"] else None,
                    "attempts_per_accepted_clip": m["video_attempts_per_accepted_clip"],
                    "first_attempt_rate": first_attempt_rate(con, [u["code"]])["rate"],
                    "production_hours": round(u["production_s"] / 3600, 2),
                    "lipsync_rejection_rate": round(lip[0] / lip[1], 3) if lip[1] else None,
                    "waste_credits": u["waste_credits"]})
    return out


def rework_seconds(con, units: list[str] | None = None) -> float:
    """Measured operation time spent on attempts that were later rejected, failed or superseded."""
    w, args = _where(units)
    r = con.execute(f"SELECT SUM(a.duration_s) FROM attempt a WHERE a.status IN ('REJECTED','FAILED','SUPERSEDED'){w}", args).fetchone()
    return round(r[0] or 0, 1)


def snapshot(con, units: list[str] | None = None) -> dict[str, Any]:
    """The exact numbers a report or experiment baseline is built from."""
    us = units or [r["code"] for r in report.unit_pivot(con) if r["kind"] != "library" and r["attempts"]]
    pv = [r for r in report.unit_pivot(con) if r["code"] in us]
    return {"units": us, "taken_at": _now(), "unit_pivot": pv,
            "bottlenecks": bottlenecks(con, us), "first_attempt": first_attempt_rate(con, us),
            "rejections": rejection_reasons(con, us), "rework_seconds": rework_seconds(con, us),
            "metrics": {u: report.metrics(con, u) for u in us}, "trends": [t for t in trends(con) if t["unit"] in us]}


# ------------------------------------------------------------------ experiments

EXP_FLOW = {"PROPOSED": {"APPROVED", "REJECTED"}, "APPROVED": {"TESTING", "REJECTED"},
            "TESTING": {"ACCEPTED", "REJECTED", "REVERTED"}, "ACCEPTED": {"REVERTED"}, "REJECTED": set(), "REVERTED": set()}


def propose(con, *, title: str, problem: str, stage: str, hypothesis: str, change: str, baseline_units: list[str],
            test_scope: str, config_before: int | None = None) -> str:
    with db.tx(con):
        n = con.execute("SELECT COUNT(*) FROM experiment").fetchone()[0] + 1
        code = f"EXP-{n:03d}"
        snap = snapshot(con, baseline_units)
        con.execute("INSERT INTO experiment(code,title,problem,stage,hypothesis,proposed_change,baseline_json,baseline_scope,"
                    "config_before,test_scope) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (code, title, problem, stage, hypothesis, change, json.dumps(snap, default=str), ",".join(baseline_units),
                     config_before, test_scope))
        eid = con.execute("SELECT id FROM experiment WHERE code=?", (code,)).fetchone()[0]
        con.execute("INSERT INTO experiment_event(experiment_id,at,status,note,by) VALUES (?,?,?,?,?)",
                    (eid, _now(), "PROPOSED", "baseline snapshot stored", "agent"))
    return code


def set_experiment_status(con, code: str, status: str, *, note: str = "", owner_statement: str | None = None,
                          outcome: str | None = None, results_units: list[str] | None = None,
                          quality_eval: str | None = None) -> None:
    row = con.execute("SELECT id, status FROM experiment WHERE code=?", (code,)).fetchone()
    if not row:
        raise ValueError(f"unknown experiment {code}")
    if status not in EXP_FLOW[row["status"]]:
        raise ValueError(f"{code}: {row['status']} -> {status} not allowed")
    if status in ("APPROVED", "ACCEPTED", "REVERTED") and not owner_statement:
        raise ValueError(f"{status} needs the owner's own words (owner_statement)")
    if status in ("ACCEPTED", "REJECTED", "REVERTED") and row["status"] == "TESTING" and not outcome:
        raise ValueError("closing a tested experiment needs an outcome classification")
    with db.tx(con):
        upd = {"status": status, "updated_at": _now()}
        if owner_statement:
            upd["approved_statement"] = owner_statement
        if outcome:
            upd["outcome"] = outcome
        if quality_eval:
            upd["quality_eval"] = quality_eval
        if status == "TESTING":
            upd["implemented_on"] = _now()
        if results_units:
            upd["results_json"] = json.dumps(snapshot(con, results_units), default=str)
        con.execute(f"UPDATE experiment SET {','.join(k + '=?' for k in upd)} WHERE id=?", list(upd.values()) + [row["id"]])
        con.execute("INSERT INTO experiment_event(experiment_id,at,status,note,by) VALUES (?,?,?,?,?)",
                    (row["id"], _now(), status, note, "owner" if owner_statement else "agent"))


# ------------------------------------------------------------------ reports

def write_report(con, units: list[str], out_dir: Path, interpretation: str | None = None) -> Path:
    """Markdown report from DB numbers only. `interpretation` (Claude's reading of these numbers) is optional and
    clearly separated; it may not contain numbers that are not in the snapshot."""
    from .sources.pipeline import ANALYTICS
    snap = snapshot(con, units)
    out_dir = out_dir or ANALYTICS / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    scope = units[0] if len(units) == 1 else f"{units[0]}..{units[-1]}"
    path = out_dir / f"{snap['taken_at'][:10]}_{scope}.md"
    L = [f"# Production analysis — {scope}", "", f"Generated {snap['taken_at']} from `analytics/production.db` "
         f"(numbers only; interpretation, if any, is marked).", "", "## 1. Totals", "",
         "| unit | Kling credits | USD | attempts | accepted | rejected+failed | superseded | waste credits | production h | owner wait h |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    for u in snap["unit_pivot"]:
        L.append(f"| {u['code']} | {u['credits'] or 0:g} | {u['usd'] or 0:.2f}{' (est.)' if u['usd_est'] else ''} | {u['attempts']} | "
                 f"{u['accepted']} | {u['rejected']} | {u['superseded']} | {u['waste_credits'] or 0:g} | "
                 f"{u['production_s'] / 3600:.1f} | {u['owner_wait_s'] / 3600:.1f} |")
    fa = snap["first_attempt"]
    L += ["", f"First-attempt acceptance (video clips): {fa['first_attempt_accepted']} of {fa['clips']}"
          + (f" ({fa['rate']:.0%})" if fa["rate"] is not None else ""),
          f"Measured operation time on rejected / failed / superseded attempts (rework): {snap['rework_seconds'] / 3600:.2f} h", "",
          "## 2. Bottlenecks (stage × provider, ranked by cost then time)", "",
          "| stage | provider | attempts | accepted outputs | attempts/accepted | rejection rate | credits | USD | op time h | waste credits | enough data |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for b in snap["bottlenecks"]:
        rr = "—" if b["rejection_rate"] is None else f"{b['rejection_rate']:.0%}"
        L.append(f"| {b['op_type']} | {b['provider']} | {b['n']} | {b['acc_outputs']} | {b['attempts_per_accepted'] or '—'} | "
                 f"{rr} | {b['credits'] or 0:g} | {b['usd'] or 0:.2f} | {(b['secs'] or 0) / 3600:.2f} | {b['waste_credits'] or 0:g} | "
                 f"{'yes' if b['enough_data'] else 'no (<3)'} |")
    L += ["", "## 3. Rejections and replacements (with reasons)", "", "| stage | clip | status | kind | credits | USD | reason |", "|---|---|---|---|---|---|---|"]
    for r in snap["rejections"]:
        L.append(f"| {r['op_type']} | {r['clip'] or '—'} | {r['status']} | {r['failure_kind'] or '—'} | {r['credits'] or 0:g} | "
                 f"{r['usd'] or 0:.2f} | {(r['rejection_reason'] or '').replace('|', '/')[:160]} |")
    L += ["", "## 4. Trends", ""]
    if len(snap["trends"]) < 2:
        L.append("Only one production unit has data: no cross-episode trend yet (baseline only).")
    else:
        L += ["| unit | credits/finished min | attempts/accepted clip | first-attempt rate | production h | lip-sync rejection |",
              "|---|---|---|---|---|---|"]
        for t in snap["trends"]:
            L.append(f"| {t['unit']} | {t['credits_per_finished_minute'] or '—'} | {t['attempts_per_accepted_clip'] or '—'} | "
                     f"{t['first_attempt_rate'] if t['first_attempt_rate'] is not None else '—'} | {t['production_hours']} | "
                     f"{t['lipsync_rejection_rate'] if t['lipsync_rejection_rate'] is not None else '—'} |")
    L += ["", "## 5. Interpretation" + (" (Claude, from the numbers above)" if interpretation else ""), "",
          interpretation or "_Not written. Interpretation must only use the numbers above and the knowledge base._", ""]
    path.write_text("\n".join(L), encoding="utf-8")
    with db.tx(con):
        con.execute("INSERT OR REPLACE INTO analysis_report(created_at, scope, path, metrics_json, interpreted_by) VALUES (?,?,?,?,?)",
                    (snap["taken_at"], scope, str(path), json.dumps(snap, default=str), "agent" if interpretation else None))
    return path
