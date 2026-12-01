"""JSON views for the dashboard front end (lib/prod_analytics/web). Pure read-side; every value keeps its basis."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from . import adapter, budget, report, series_root


def _budgets(con, unit: str | None = None) -> list[dict]:
    return [{"scope": b.scope, "resource": b.resource, "component": b.component, "limit": b.limit, "spent": b.spent,
             "remaining": b.remaining, "unknown": b.unknown, "statement": b.statement, "units": b.units,
             "expires_at": b.expires_at} for b in budget.status(con, unit)]


def _units_nav(con) -> list[dict]:
    rows = con.execute("SELECT u.code, u.kind, (SELECT COUNT(*) FROM attempt a WHERE a.unit_id=u.id) n FROM unit u "
                       "ORDER BY " + adapter.kind_rank_sql("u.kind") + ", u.code").fetchall()
    return [{"code": r[0], "kind": r[1], "attempts": r[2]} for r in rows]


def meta(con) -> dict:
    return {**project_meta(con), "units": _units_nav(con),
            "seasons": [r[0] for r in con.execute("SELECT number FROM season ORDER BY number")],
            "updated_at": con.execute("SELECT MAX(updated_at) FROM ingest_state").fetchone()[0]}


def project_meta(con) -> dict:
    """Project facts for the dashboard shell: display title, language, the unit it opens on, the resources charged."""
    from lib import production_settings
    cfg = series_root.CONFIG
    locale = str(production_settings.get("analytics.locale") or "en").lower()
    # the unit with the most recent activity (a project with one unit: that unit)
    row = con.execute("SELECT u.code FROM unit u JOIN attempt a ON a.unit_id=u.id "
                      "GROUP BY u.id ORDER BY MAX(COALESCE(a.finished_at, a.started_at, a.created_at)) DESC LIMIT 1").fetchone()
    return {"title": cfg.title if cfg else adapter.project_code(),
            "locale": locale if locale in ("en", "ru") else "en",
            "active_unit": row[0] if row else None,
            "resources": [r[0] for r in con.execute("SELECT DISTINCT resource FROM charge ORDER BY resource")]}


def _time(t: dict, con, unit_id: int | None = None) -> dict:
    return {"production_s": t["production_wall_clock_union"],
            "claude_s": report._union_for(con, ("claude_tool", "claude_turn"), unit_id),
            "claude_tool_s": t["claude_tool"]["seconds"], "external_s": t["external_wait"]["seconds"],
            "local_s": t["local_compute"]["seconds"], "owner_wait_s": t["owner_wait"]["seconds"],
            "calendar": t["calendar_span"]}


def overview(con) -> dict:
    t = report.time_breakdown(con)
    return {"units": report.unit_pivot(con), "metrics": report.metrics(con), "time": _time(t, con),
            "ops": report.op_status_pivot(con), "days": report.day_pivot(con), "budgets": _budgets(con),
            "compare": report.compare(con), "regeneration": report.regeneration(con)}


def season(con, n: int) -> dict:
    return {"season": n, "units": report.unit_pivot(con, n)}


def unit(con, code: str) -> dict | None:
    u = con.execute("SELECT * FROM unit WHERE code=?", (code,)).fetchone()
    if not u:
        return None
    t = report.time_breakdown(con, code)
    clips = [dict(r) for r in con.execute(
        "SELECT clip, status, COUNT(*) n FROM attempt WHERE unit_id=? AND op_type='video' GROUP BY clip, status ORDER BY clip",
        (u["id"],))]
    top = [dict(r) for r in con.execute(
        "SELECT started_at, category, label, duration_s, basis FROM activity WHERE unit_id=? AND category IN "
        "('external_wait','local_compute','claude_tool') AND duration_s IS NOT NULL ORDER BY duration_s DESC LIMIT 15",
        (u["id"],))]
    pv = next((r for r in report.unit_pivot(con) if r["code"] == code), {})
    return {"unit": dict(u), "summary": pv, "metrics": report.metrics(con, code), "time": _time(t, con, u["id"]),
            "shots": report.shot_pivot(con, code), "clips": clips, "ops": report.op_status_pivot(con, code),
            "days": report.day_pivot(con, code), "top": top, "budgets": _budgets(con, code),
            "compare": report.compare(con, code), "regeneration": report.regeneration(con, code)}


def shot(con, code: str, shot_code: str) -> dict | None:
    u = con.execute("SELECT id FROM unit WHERE code=?", (code,)).fetchone()
    sh = u and con.execute("SELECT sh.*, sc.number scene FROM shot sh LEFT JOIN scene sc ON sc.id=sh.scene_id "
                           "WHERE sh.unit_id=? AND sh.code=?", (u[0], shot_code)).fetchone()
    if not sh:
        return None
    atts = []
    for a in con.execute("SELECT * FROM attempt WHERE shot_id=? ORDER BY CASE op_type WHEN 'video' THEN 0 WHEN 'lipsync' "
                         "THEN 1 WHEN 'composite' THEN 2 ELSE 3 END, clip, attempt_no, started_at", (sh["id"],)):
        d = {k: a[k] for k in a.keys() if k not in ("params_json",)}
        d["charges"] = [dict(c) for c in con.execute("SELECT resource, amount, basis, note FROM charge WHERE attempt_id=?", (a["id"],))]
        d["inputs"] = [dict(r) for r in con.execute(
            "SELECT i.role, s.path FROM attempt_input i JOIN asset s ON s.id=i.asset_id WHERE i.attempt_id=?", (a["id"],))]
        d["has_output"] = bool(a["output_path"] and Path(a["output_path"]).exists())
        atts.append(d)
    final = [r[0] for r in con.execute("SELECT a.path FROM asset_use u JOIN asset a ON a.id=u.asset_id WHERE u.shot_id=? "
                                       "AND u.role='final_clip'", (sh["id"],))]
    feats = [dict(r) for r in con.execute("SELECT clip, name, value FROM shot_feature WHERE shot_id=? ORDER BY clip, name", (sh["id"],))]
    return {"unit": code, "shot": dict(sh), "attempts": atts, "final": final, "features": feats}


def attempts(con, limit: int = 2000) -> list[dict]:
    rows = con.execute(
        "SELECT a.id, a.op_type, a.provider, a.model, a.status, a.failure_kind, a.rejection_reason, a.clip, a.attempt_no, "
        "a.started_at, a.finished_at, a.duration_s, a.historical, u.code unit, s.code shot, "
        "(SELECT amount FROM charge WHERE attempt_id=a.id AND resource='kling_credits') credits, "
        "(SELECT amount FROM charge WHERE attempt_id=a.id AND resource='usd') usd, "
        "(SELECT basis FROM charge WHERE attempt_id=a.id AND resource='usd') usd_basis "
        "FROM attempt a LEFT JOIN unit u ON u.id=a.unit_id LEFT JOIN shot s ON s.id=a.shot_id "
        "ORDER BY COALESCE(a.finished_at, a.started_at) DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def budgets_view(con) -> dict[str, Any]:
    covered = budget.covered_units(con)
    spending = [r[0] for r in con.execute(
        "SELECT DISTINCT u.code FROM unit u JOIN attempt a ON a.unit_id=u.id JOIN charge c ON c.attempt_id=a.id "
        "WHERE c.amount > 0 ORDER BY u.code")]
    uncovered = [c for c in spending if c not in covered]
    return {"budgets": _budgets(con), "unbudgeted_units": uncovered, "unbudgeted_segments": uncovered}


def optimization(con, units: list[str] | None = None) -> dict:
    import json as _j
    from . import optimize
    know = []
    for k in con.execute("SELECT * FROM knowledge WHERE status='active' ORDER BY code"):
        ev = []
        for e in _j.loads(k["evidence_json"]):
            if e.get("kind") == "attempt":
                r = con.execute("SELECT a.status, a.clip, u.code unit, s.code shot FROM attempt a LEFT JOIN unit u ON u.id=a.unit_id "
                                "LEFT JOIN shot s ON s.id=a.shot_id WHERE a.natural_key=?", (e["key"],)).fetchone()
                ev.append({**e, **(dict(r) if r else {})})
            else:
                ev.append(e)
        know.append({**dict(k), "evidence": ev})
    from . import knowledge as _k
    rem = []
    for r in con.execute("SELECT * FROM remediation ORDER BY natural_key"):
        d = dict(r)
        d["problem_attempts"] = _j.loads(r["problem_attempts"]); d["result_attempts"] = _j.loads(r["result_attempts"] or "[]")
        rem.append(d)
    return {
        "remediations": rem, "remedy_stats": _k.remedy_stats(con),
        "units": units, "bottlenecks": optimize.bottlenecks(con, units), "first_attempt": optimize.first_attempt_rate(con, units),
        "rework_seconds": optimize.rework_seconds(con, units), "rejections": optimize.rejection_reasons(con, units),
        "trends": optimize.trends(con),
        "experiments": [dict(r) for r in con.execute("SELECT id, code, title, problem, stage, hypothesis, proposed_change, test_scope, "
                                                      "status, outcome, quality_eval, cost_delta, time_delta, approved_statement, "
                                                      "implemented_on, created_at, updated_at FROM experiment ORDER BY id DESC")],
        "knowledge": know,
        "configs": [dict(r) for r in con.execute("SELECT component, version, effective_from, effective_to, source, notes, content_json "
                                                  "FROM config_version ORDER BY component, version")],
        "reports": [dict(r) for r in con.execute("SELECT id, created_at, scope, path, interpreted_by FROM analysis_report ORDER BY id DESC")],
    }


# --------------------------------------------------------------------------- FilmCrewCodex professional analytics

FCC_VIEWS = ("overview", "skills", "routing", "workflows", "decisions", "defects", "corrections", "reviews", "gates",
             "autonomy", "tokens", "economics", "versions")


def fcc(con, view: str, project: int | None = None) -> dict | None:
    from . import report_fcc
    if view not in FCC_VIEWS:
        return None
    return getattr(report_fcc, view)(con, project)


def fcc_all(con, project: int | None = None) -> dict:
    """Everything the Professional page shows, in one call (the page is small; one round trip)."""
    from . import report_fcc
    return {v: getattr(report_fcc, v)(con, project) for v in FCC_VIEWS}


def fcc_retro(con, project: int | None = None) -> dict:
    from . import retro_fcc
    return retro_fcc.build(con, project)
