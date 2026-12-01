"""Read-side queries shared by the CLI and the dashboard. Measured facts only; every number carries its basis."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

CATEGORIES = ("claude_tool", "claude_turn", "external_wait", "local_compute", "owner_wait")


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def union_seconds(intervals: list[tuple[str, str]]) -> float:
    """Total covered time of possibly overlapping intervals (no double counting)."""
    iv = sorted((_ts(a), _ts(b)) for a, b in intervals if a and b and b > a)
    total, cur_s, cur_e = 0.0, None, None
    for s, e in iv:
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    return round(total, 1)


def time_breakdown(con, unit: str | None = None) -> dict[str, Any]:
    where, args = ("JOIN unit u ON u.id=a.unit_id WHERE u.code=?", [unit]) if unit else ("WHERE 1=1", [])
    out: dict[str, Any] = {}
    allrows = []
    for cat in CATEGORIES:
        rows = con.execute(f"SELECT a.started_at, a.finished_at, a.basis FROM activity a {where} AND a.category=?",
                           args + [cat]).fetchall()
        iv = [(r[0], r[1]) for r in rows]
        out[cat] = {"seconds": union_seconds(iv), "intervals": len(iv),
                    "basis": "approximate" if any(r[2] == "approximate" for r in rows) else "actual"}
        if cat != "owner_wait":
            allrows += iv
    out["production_wall_clock_union"] = union_seconds(allrows)   # any production activity, overlaps merged
    span = con.execute(f"SELECT MIN(a.started_at), MAX(a.finished_at) FROM activity a {where}", args).fetchone()
    out["calendar_span"] = {"from": span[0], "to": span[1],
                            "seconds": round(_ts(span[1]) - _ts(span[0]), 1) if span[0] and span[1] else None}
    return out


def cost_breakdown(con, unit: str | None = None, group: str = "a.provider") -> list[dict]:
    where, args = ("JOIN unit u ON u.id=a.unit_id WHERE u.code=?", [unit]) if unit else ("WHERE 1=1", [])
    rows = con.execute(
        f"SELECT {group} AS grp, c.resource, c.basis, COUNT(*) n, ROUND(SUM(c.amount),4) amount, "
        f"SUM(c.amount IS NULL) unknown FROM charge c JOIN attempt a ON a.id=c.attempt_id {where} "
        f"GROUP BY grp, c.resource, c.basis ORDER BY grp, c.resource", args).fetchall()
    return [dict(r) for r in rows]


def attempt_stats(con, unit: str | None = None) -> list[dict]:
    where, args = ("JOIN unit u ON u.id=a.unit_id WHERE u.code=?", [unit]) if unit else ("WHERE 1=1", [])
    rows = con.execute(
        f"SELECT a.op_type, a.provider, COUNT(*) total, "
        f"SUM(a.status='ACCEPTED') accepted, SUM(a.status='REJECTED') rejected, SUM(a.status='FAILED') failed, "
        f"SUM(a.status='SUPERSEDED') superseded, SUM(a.status='COMPLETED') undecided, "
        f"ROUND(SUM(a.duration_s)/3600.0, 2) hours FROM attempt a {where} GROUP BY a.op_type, a.provider "
        f"ORDER BY total DESC", args).fetchall()
    return [dict(r) for r in rows]


def metrics(con, unit: str | None = None) -> dict[str, Any]:
    """PRODUCTION_METRICS.md definitions. None when the inputs are missing (never guessed)."""
    where, args = ("JOIN unit u ON u.id=a.unit_id WHERE u.code=? AND", [unit]) if unit else ("WHERE", [])
    v = con.execute(f"SELECT SUM(a.status IN ('ACCEPTED','SUPERSEDED')), SUM(a.status IN ('ACCEPTED','REJECTED','SUPERSEDED','COMPLETED')), "
                    f"COUNT(*), COUNT(DISTINCT CASE WHEN a.status='ACCEPTED' THEN a.clip END) "
                    f"FROM attempt a {where} a.op_type='video'", args).fetchone()
    acc, completed, total, acc_clips = v
    waste = con.execute(f"SELECT c.resource, ROUND(SUM(c.amount),4) FROM charge c JOIN attempt a ON a.id=c.attempt_id "
                        f"{where} a.status IN ('REJECTED','FAILED') GROUP BY c.resource", args).fetchall()
    vid = con.execute(f"SELECT ROUND(SUM(c.amount),4) FROM charge c JOIN attempt a ON a.id=c.attempt_id {where} "
                      f"a.op_type='video' AND c.resource='kling_credits'", args).fetchone()[0]
    acc_secs = con.execute(f"SELECT ROUND(SUM(a.output_duration_s),2) FROM attempt a {where} a.op_type='video' "
                           f"AND a.status='ACCEPTED'", args).fetchone()[0]
    return {
        "video_acceptance_rate": round(acc / completed, 3) if completed else None,
        "video_attempts_per_accepted_clip": round(total / acc_clips, 2) if acc_clips else None,
        "wasted": {r[0]: r[1] for r in waste},
        "kling_credits_total": vid,
        "credits_per_accepted_generated_second": round(vid / acc_secs, 2) if vid and acc_secs else None,
        "note": "accepted = currently in use; SUPERSEDED clips were accepted, then replaced (counted as accepted "
                "for the acceptance rate, as waste nowhere)",
    }


COMPARE_FEATURES = ("class", "tail_frame", "resolution", "lipsync_speaker", "dialogue_lines", "clip_duration_s")
MIN_GROUP = 3  # accepted clips needed before a group is treated as a finding


def compare(con, unit: str | None = None) -> list[dict]:
    """Video attempts grouped by model × shot feature: attempts, accepted clips, rejection rate, credits.
    Groups with fewer than MIN_GROUP accepted clips are flagged 'too few' (shown, never interpreted)."""
    where, args = ("AND u.code=?", [unit]) if unit else ("", [])
    out = []
    for feat in COMPARE_FEATURES:
        rows = con.execute(
            "SELECT a.model, COALESCE(fc.value, fs.value) val, COUNT(*) n, "
            "COUNT(DISTINCT CASE WHEN a.status IN ('ACCEPTED','SUPERSEDED') THEN a.unit_id || ':' || a.clip END) acc, "
            "SUM(a.status='REJECTED') rej, SUM(a.status='FAILED') failed, "
            "ROUND(SUM((SELECT amount FROM charge c WHERE c.attempt_id=a.id AND c.resource='kling_credits')),1) credits "
            "FROM attempt a JOIN unit u ON u.id=a.unit_id "
            "LEFT JOIN shot_feature fc ON fc.shot_id=a.shot_id AND fc.clip=a.clip AND fc.name=? "
            "LEFT JOIN shot_feature fs ON fs.shot_id=a.shot_id AND fs.clip='' AND fs.name=? "
            f"WHERE a.op_type='video' {where} GROUP BY a.model, val ORDER BY a.model, val", [feat, feat] + args).fetchall()
        for r in rows:
            out.append({"feature": feat, "model": r[0], "value": r[1], "attempts": r[2], "accepted": r[3],
                        "rejected": r[4], "failed": r[5], "credits": r[6],
                        "attempts_per_accepted": round(r[2] / r[3], 2) if r[3] else None,
                        "enough_data": (r[3] or 0) >= MIN_GROUP})
    return out


def regeneration(con, unit: str | None = None) -> dict[str, Any]:
    """Controlled regeneration: failures by cause code (with their credits), acceptance by
    generation mode and by prompt version, the effect of each kind of correction (the variables a retry changed →
    was that attempt accepted), and how much of the video credit is still an estimate. Observed failures only: a
    code comes from a rejection or a retry record; hypotheses stay in failure_hypothesis, never counted as causes."""
    where, args = ("AND u.code=?", [unit]) if unit else ("", [])
    base = ("FROM attempt a JOIN unit u ON u.id=a.unit_id "
            "LEFT JOIN charge c ON c.attempt_id=a.id AND c.resource='kling_credits' WHERE a.op_type='video' ")
    acc = "a.status IN ('ACCEPTED','SUPERSEDED')"
    failures = con.execute(f"SELECT a.failure_code, COUNT(*), ROUND(SUM(c.amount),1) {base} AND a.failure_code IS NOT NULL "
                           f"{where} GROUP BY a.failure_code ORDER BY COUNT(*) DESC", args).fetchall()

    def by(col: str) -> list[dict]:
        rows = con.execute(f"SELECT {col}, COUNT(*), SUM({acc}), ROUND(SUM(c.amount),1) {base} {where} GROUP BY {col} "
                           f"ORDER BY {col}", args).fetchall()
        return [{"value": r[0], "attempts": r[1], "accepted": r[2] or 0, "credits": r[3],
                 "acceptance": round((r[2] or 0) / r[1], 2) if r[1] else None, "enough_data": (r[2] or 0) >= MIN_GROUP}
                for r in rows]
    fixes: dict[str, dict] = {}
    for ch, ok in con.execute(f"SELECT a.changes_json, {acc} {base} AND a.changes_json IS NOT NULL {where}", args):
        changed = (json.loads(ch) or {}).get("changed")
        k = "unknown" if changed is None else "+".join(changed) if changed else "unchanged"   # None: an old ledger
        f = fixes.setdefault(k, {"retries": 0, "accepted": 0})
        f["retries"] += 1
        f["accepted"] += int(bool(ok))
    basis = con.execute(f"SELECT c.basis, ROUND(SUM(c.amount),1) {base} AND c.amount IS NOT NULL {where} GROUP BY c.basis",
                        args).fetchall()
    return {"failures": [{"code": r[0], "attempts": r[1], "credits": r[2]} for r in failures],
            "by_mode": by("a.mode"), "by_prompt_version": by("a.prompt_version"),
            "corrections": {k: {**v, "acceptance": round(v["accepted"] / v["retries"], 2)} for k, v in sorted(fixes.items())},
            "credits_by_basis": {r[0]: r[1] for r in basis}}


# ------------------------------------------------------------------ pivots for the dashboard

def _union_for(con, cats: tuple[str, ...], unit_id: int | None = None, day: str | None = None) -> float:
    q = f"SELECT started_at, finished_at FROM activity WHERE category IN ({','.join('?' * len(cats))})"
    args: list = list(cats)
    if unit_id is not None:
        q += " AND unit_id=?"
        args.append(unit_id)
    if day:
        q += " AND substr(started_at,1,10)=?"
        args.append(day)
    return union_seconds([(r[0], r[1]) for r in con.execute(q, args)])


PRODUCTION_CATS = ("claude_tool", "claude_turn", "external_wait", "local_compute")


def unit_pivot(con, season: int = 1) -> list[dict]:
    """One row per unit: money, attempts, outcomes, waste and time (interval unions)."""
    from . import adapter
    out = []
    for u in con.execute("SELECT u.* FROM unit u JOIN season s ON s.id=u.season_id WHERE s.number=? ORDER BY "
                         + adapter.kind_rank_sql("u.kind") + ", u.code", (season,)):
        r = con.execute(
            "SELECT COUNT(*), SUM(op_type='video'), SUM(status='ACCEPTED'), SUM(status IN ('REJECTED','FAILED')), "
            "SUM(status='SUPERSEDED'), SUM(status='COMPLETED') FROM attempt WHERE unit_id=?", (u["id"],)).fetchone()
        c = con.execute(
            "SELECT ROUND(SUM(CASE WHEN c.resource='kling_credits' THEN c.amount END),1), "
            "ROUND(SUM(CASE WHEN c.resource='usd' THEN c.amount END),2), "
            "MAX(CASE WHEN c.resource='usd' AND c.basis='estimated' THEN 1 ELSE 0 END), "
            "ROUND(SUM(CASE WHEN c.resource='kling_credits' AND a.status IN ('REJECTED','FAILED') THEN c.amount END),1), "
            "ROUND(SUM(CASE WHEN c.resource='usd' AND a.status IN ('REJECTED','FAILED') THEN c.amount END),2) "
            "FROM charge c JOIN attempt a ON a.id=c.attempt_id WHERE a.unit_id=?", (u["id"],)).fetchone()
        out.append({"code": u["code"], "kind": u["kind"], "status": u["status"], "final_s": u["final_duration_s"],
                    "attempts": r[0] or 0, "video": r[1] or 0, "accepted": r[2] or 0, "rejected": r[3] or 0,
                    "superseded": r[4] or 0, "undecided": r[5] or 0, "credits": c[0], "usd": c[1], "usd_est": bool(c[2]),
                    "waste_credits": c[3], "waste_usd": c[4],
                    "claude_s": _union_for(con, ("claude_tool", "claude_turn"), u["id"]),
                    "external_s": _union_for(con, ("external_wait",), u["id"]),
                    "local_s": _union_for(con, ("local_compute",), u["id"]),
                    "production_s": _union_for(con, PRODUCTION_CATS, u["id"]),
                    "owner_wait_s": _union_for(con, ("owner_wait",), u["id"])})
    return out


SHOT_OPS = ("video", "frame_image", "lipsync", "composite")


def shot_pivot(con, unit: str) -> list[dict]:
    """Shots × operation kinds: accepted/total per kind, credits, $, operation time, final-cut clips."""
    uid = con.execute("SELECT id FROM unit WHERE code=?", (unit,)).fetchone()
    if not uid:
        return []
    out = []
    for sh in con.execute("SELECT sh.*, sc.number scene FROM shot sh LEFT JOIN scene sc ON sc.id=sh.scene_id "
                          "WHERE sh.unit_id=? ORDER BY sh.code", (uid[0],)):
        ops = {}
        for op in SHOT_OPS:
            r = con.execute("SELECT COUNT(*), SUM(status='ACCEPTED'), SUM(status IN ('REJECTED','FAILED')) FROM attempt "
                            "WHERE shot_id=? AND op_type=?", (sh["id"], op)).fetchone()
            ops[op] = {"total": r[0] or 0, "accepted": r[1] or 0, "rejected": r[2] or 0}
        c = con.execute("SELECT ROUND(SUM(CASE WHEN c.resource='kling_credits' THEN c.amount END),1), "
                        "ROUND(SUM(CASE WHEN c.resource='usd' THEN c.amount END),2) FROM charge c "
                        "JOIN attempt a ON a.id=c.attempt_id WHERE a.shot_id=?", (sh["id"],)).fetchone()
        t = con.execute("SELECT SUM(duration_s), COUNT(*) FROM attempt WHERE shot_id=?", (sh["id"],)).fetchone()
        final = [r[0] for r in con.execute("SELECT a.path FROM asset_use u JOIN asset a ON a.id=u.asset_id "
                                           "WHERE u.shot_id=? AND u.role='final_clip'", (sh["id"],))]
        out.append({"code": sh["code"], "scene": sh["scene"], "description": sh["description"], "status": sh["status"],
                    "ops": ops, "credits": c[0], "usd": c[1], "op_seconds": t[0], "attempts": t[1] or 0, "final": final})
    return out


STATUSES = ("ACCEPTED", "SUPERSEDED", "REJECTED", "FAILED", "COMPLETED", "RUNNING", "QUEUED", "CANCELLED")


def op_status_pivot(con, unit: str | None = None) -> list[dict]:
    where, args = ("JOIN unit u ON u.id=a.unit_id WHERE u.code=?", [unit]) if unit else ("WHERE 1=1", [])
    cols = ", ".join(f"SUM(a.status='{s}')" for s in STATUSES)
    rows = con.execute(f"SELECT a.op_type, a.provider, COUNT(*), {cols}, ROUND(SUM(a.duration_s)) FROM attempt a {where} "
                       f"GROUP BY a.op_type, a.provider ORDER BY COUNT(*) DESC", args).fetchall()
    return [{"op": r[0], "provider": r[1], "total": r[2], **{s: r[3 + i] or 0 for i, s in enumerate(STATUSES)},
             "seconds": r[3 + len(STATUSES)]} for r in rows]


def day_pivot(con, unit: str | None = None) -> list[dict]:
    """Per UTC day: Claude active, external services, local compute, production union, owner wait."""
    uid = None
    if unit:
        row = con.execute("SELECT id FROM unit WHERE code=?", (unit,)).fetchone()
        uid = row[0] if row else -1
    q = "SELECT DISTINCT substr(started_at,1,10) FROM activity" + (" WHERE unit_id=?" if uid is not None else "") + " ORDER BY 1"
    days = [r[0] for r in con.execute(q, (uid,) if uid is not None else ())]
    return [{"day": d, "claude_s": _union_for(con, ("claude_tool", "claude_turn"), uid, d),
             "external_s": _union_for(con, ("external_wait",), uid, d),
             "local_s": _union_for(con, ("local_compute",), uid, d),
             "production_s": _union_for(con, PRODUCTION_CATS, uid, d),
             "owner_wait_s": _union_for(con, ("owner_wait",), uid, d)} for d in days]
