"""Production knowledge base + baseline configuration versions, read from the project's own data files.

``<series>/analytics/knowledge.jsonl`` holds one JSON object per line:

    {"type": "knowledge", "code": "K-001", "category": "...", "stage": "...", "title": "...", "body": "...",
     "evidence": [["kling", "<generationId prefix>"], ["output", "<path substring>"], ["failed_clip", "<clip>"],
                  ["file", "<repo-relative path>"]], "confidence": "...", "source": "...",
     "status": "retracted|superseded" (optional), "status_note": "..." (optional, appended to the body)}
    {"type": "config", "component": "...", "version": "v1", "content": {...}, "source": "...",
     "effective_from": "YYYY-MM-DD", "notes": "..."}

and ``remediations.jsonl`` (written by ``python -m lib.prod_analytics remedy`` during production, and hand-seeded by the
project) one remediation per line. Both are ingested idempotently (INSERT by code); an entry whose evidence cannot
be resolved is stored with the unresolved selector listed, never with invented ids. OpenMontage ships no knowledge.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import db


def _resolve(con, sel: tuple[str, str]) -> dict:
    kind, val = sel
    if kind == "kling":
        r = con.execute("SELECT natural_key FROM attempt WHERE provider='kling' AND external_id LIKE ?", (val + "%",)).fetchone()
        return {"kind": "attempt", "key": r[0]} if r else {"kind": "unresolved", "selector": f"kling:{val}"}
    if kind == "output":
        r = con.execute("SELECT natural_key FROM attempt WHERE output_path LIKE ? ORDER BY id DESC", ("%" + val + "%",)).fetchone()
        return {"kind": "attempt", "key": r[0]} if r else {"kind": "unresolved", "selector": f"output:{val}"}
    if kind == "failed_clip":
        r = con.execute("SELECT natural_key FROM attempt WHERE provider='kling' AND status='FAILED' AND clip=?", (val,)).fetchone()
        return {"kind": "attempt", "key": r[0]} if r else {"kind": "unresolved", "selector": f"failed_clip:{val}"}
    return _file_evidence(val)


def _file_evidence(path: str) -> dict:
    """A repo-relative file; if it belonged to a series folder that was archived (production_settings.yaml
    `archives`), point at the archive instead of a path that no longer exists."""
    from lib import production_settings
    parts = path.split("/")
    if len(parts) > 2 and parts[0] == "projects" and parts[1] == "_series":
        archive = (production_settings.get("archives") or {}).get(parts[2])
        if archive:
            return {"kind": "archived_file", "archive": str(Path(archive).expanduser()), "path": "/".join(parts[2:])}
    return {"kind": "file", "path": path}


def _jsonl(path: Path) -> list[dict]:
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{n}: not JSON ({exc})") from exc
        if isinstance(rec, dict):
            out.append(rec)
    return out


def seed(con) -> int:
    """Knowledge entries and configuration baselines from <series>/analytics/knowledge.jsonl."""
    from .sources.pipeline import ANALYTICS
    path = ANALYTICS / "knowledge.jsonl"
    if not path.exists():
        return 0
    n = 0
    recs = _jsonl(path)
    with db.tx(con):
        for r in recs:
            if r.get("type") == "config":
                con.execute("INSERT OR IGNORE INTO config_version(component,version,content_json,effective_from,source,notes) "
                            "VALUES (?,?,?,?,?,?)", (r["component"], r["version"], json.dumps(r.get("content") or {}),
                                                     r.get("effective_from") or "1970-01-01", r.get("source") or "knowledge.jsonl", r.get("notes")))
                continue
            if r.get("type") != "knowledge":
                continue
            code, body = r["code"], r["body"]
            evidence = [_resolve(con, tuple(s)) for s in r.get("evidence") or []]
            cur = con.execute("SELECT evidence_json FROM knowledge WHERE code=?", (code,)).fetchone()
            if cur is None:
                con.execute("INSERT INTO knowledge(code,category,stage,title,body,evidence_json,confidence,created_at,source) "
                            "VALUES (?,?,?,?,?,?,?,?,?)", (code, r["category"], r.get("stage"), r["title"], body,
                                                           json.dumps(evidence), r.get("confidence"), db.now(), r.get("source") or "knowledge.jsonl"))
                n += 1
            elif "unresolved" in cur[0]:  # evidence may resolve once the source records are ingested
                con.execute("UPDATE knowledge SET evidence_json=? WHERE code=?", (json.dumps(evidence), code))
            if r.get("status"):
                con.execute("UPDATE knowledge SET status=?, body=? WHERE code=? AND status!=?",
                            (r["status"], body + "\n\n" + (r.get("status_note") or ""), code, r["status"]))
    return n


def collect_remediation_log(con) -> int:
    """analytics/remediations.jsonl: written by `python -m lib.prod_analytics remedy …` during production, and seeded by
    the project with its past remediations (same format)."""
    from .sources.pipeline import ANALYTICS, read_new_lines
    path = ANALYTICS / "remediations.jsonl"
    if not path.exists():
        return 0
    n = 0
    with db.tx(con):
        db.set_state(con, "remediation_log", str(path), offset=0)  # re-apply (selectors may resolve later)
        for r in read_new_lines(con, "remediation_log", path):
            pa = [_resolve(con, tuple(s)) for s in r.get("problem", [])]
            ra = [_resolve(con, tuple(s)) for s in r.get("result", [])]
            con.execute("INSERT INTO remediation(natural_key,problem_attempts,problem,action,action_kind,result_attempts,outcome,"
                        "cost_note,knowledge_code,at,source) VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(natural_key) DO UPDATE SET "
                        "problem_attempts=excluded.problem_attempts, result_attempts=excluded.result_attempts, outcome=excluded.outcome, "
                        "cost_note=excluded.cost_note, knowledge_code=excluded.knowledge_code",
                        (r["code"], json.dumps(pa), r["text"], r["action"], r["kind"], json.dumps(ra), r["outcome"], r.get("cost"),
                         r.get("knowledge"), r["at"], "remediations.jsonl"))
            n += 1
    return n


def remedy_stats(con) -> list[dict]:
    """Which kinds of action work: outcomes per action kind (the learning view)."""
    rows = con.execute("SELECT action_kind, outcome, COUNT(*) FROM remediation GROUP BY action_kind, outcome").fetchall()
    out: dict = {}
    for k, o, n in rows:
        out.setdefault(k, {"action_kind": k, "solved": 0, "partly": 0, "failed": 0, "pending": 0})[o] = n
    for d in out.values():
        closed = d["solved"] + d["partly"] + d["failed"]
        d["success_rate"] = round(d["solved"] / closed, 3) if closed else None
        d["n"] = closed + d["pending"]
    return sorted(out.values(), key=lambda d: -d["n"])
