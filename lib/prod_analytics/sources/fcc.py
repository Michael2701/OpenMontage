"""FilmCrewCodex professional records → production analytics (FCC ADR-0030, docs/TELEMETRY.md in FilmCrewCodex).

Read-only on the project. Authoritative FCC records are read where they live and never copied back:
  .fcc/telemetry/events.jsonl   portable events (fcc.event@1), incremental by byte offset, deduplicated by event_id
  .fcc/runtime/skills_manifest.json   skill library versions and workflow requirements
  state/gates.jsonl             hook-side gate decisions
  reviews/*.json|md + .fcc/ledger/reviews.jsonl   independent reviews and their findings
  <state>/production.yaml       decisions, corrections, escalations, owner instructions (per segment or project)
  .fcc/owner/**                 signed owner records (counted as required owner actions; signatures are not checked
                                here — analytics is never an authorization mechanism)
Derived values (defect deduplication, correction outcome, intervention classification, pre-generation detection)
follow the documented rules below and carry a basis. FilmCrewCodex itself does not depend on any of this.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

from .. import db
from ..attrib import Attribution
from collections import defaultdict

from .pipeline import place, secs_between, to_utc

EVENT_SCHEMA = "fcc.event@1"
SPOOL = ".fcc/telemetry/events.jsonl"

_DIM = re.compile(r"^##\s*Dimension:\s*([^—\n-]+?)\s*[—-]+\s*(PASS|FAIL|UNKNOWN)\b")
_FIND = re.compile(r"^\s*(?:[-*]\s*|\|\s*)?\**F([1-5])\**\s*\|(.*)$")
_RULE = re.compile(r"\b(CK-\d+(?:\.[A-Z]\d+)?|CI-\d+|D-[A-Z0-9][A-Za-z0-9.\-]*[A-Za-z0-9])\b")
_PACKET_REF = re.compile(r"\breview\s+([0-9A-Za-z][\w.\-]*-plan-\d+)\b")
_FINDING_REF = re.compile(r"\b([0-9A-Za-z][\w.\-]*-plan-\d+)\s+(?:([a-z][a-z ]*?)\s+)?F([1-5])\b")

DIMENSION_DISCIPLINE = {
    "camera": "cinematography", "framing": "cinematography", "composition": "cinematography", "lens": "cinematography",
    "lighting": "cinematography", "blocking": "directing", "staging": "directing", "drama": "directing",
    "directing": "directing", "continuity": "script-supervision", "screen direction": "script-supervision",
    "eyeline": "script-supervision", "performance": "performance", "acting": "performance",
    "identity": "casting-identity", "plausibility": "casting-identity", "editing": "editing", "coverage": "editing",
    "sound": "sound", "technical": "technical-qc", "references": "consistency-references",
    "generation": "generation-planning", "set": "production-design", "environment": "production-design",
}
ORIGIN_DISCIPLINE = {
    "screenplay-interpretation": "directing", "directorial-intent": "directing", "canon-ambiguity": "script-supervision",
    "environment-geometry": "production-design", "character-proportions": "casting-identity",
    "character-placement": "directing", "blocking": "directing", "camera-placement": "cinematography",
    "framing": "cinematography", "lighting": "cinematography", "continuity": "script-supervision",
    "performance": "performance", "reference-preparation": "consistency-references",
    "generation-specification": "generation-planning", "model-limitation": "generation-planning", "editing": "editing",
    "sound": "sound", "technical-execution": "technical-execution", "grade": "color", "vfx-method": "vfx-supervision",
    "timed-text": "mastering-delivery", "delivery-packaging": "mastering-delivery",
}
RESERVED_REASON = {
    "story": "reserved creative authority", "screenplay": "reserved creative authority",
    "dialogue": "reserved creative authority", "character-identity": "reserved creative authority",
    "canon": "reserved creative authority", "creative-brief": "reserved creative authority",
    "protected-decision": "reserved creative authority", "budget": "budget authorization",
    "purchase": "budget authorization", "scope": "delegation scope", "delegation": "delegation scope",
    "consent-rights": "consent or rights", "publication": "publication", "final-acceptance": "final artistic acceptance",
    "authority-conflict": "contradictory authority",
}
GATE_CATEGORY = {
    "G-AUTH": "financial_authorization", "G-BUDGET": "financial_authorization", "G-RETRY": "financial_authorization",
    "G-REF-FRAME": "owner_acceptance", "G-LOCK": "owner_acceptance", "G-REVIEW": "professional_judgment",
    "G-CONSENT": "consent", "G-CONFIG": "configuration", "G-ENTRY": "technical_validation", "G-UNIT": "technical_validation",
}
PAID_PROVIDERS_EXCLUDED = ("local", "ffmpeg", "resolve", "blender", "comfyui")


# --------------------------------------------------------------------------- helpers

def projects() -> list[Path]:
    """Controlled FCC projects to ingest: OPENMONTAGE_FCC_PROJECTS (os.pathsep-separated) or the active series."""
    env = os.environ.get("OPENMONTAGE_FCC_PROJECTS")
    if env:
        return [Path(p) for p in env.split(os.pathsep) if p and (Path(p) / ".fcc").is_dir()]
    try:
        from ..series_root import require
        d = require().series_dir
    except Exception:  # noqa: BLE001 — no active series: nothing to ingest
        return []
    return [d] if (d / ".fcc").is_dir() else []


def attribution(fcc_unit: str | None) -> tuple[Attribution, str | None]:
    """An FCC unit id → (the analytics unit/shot/clip, the plan id), as the project's adapter reads it
    (``classify``). Unit schemes the adapter does not know stay FCC-only (no guess)."""
    from .. import adapter
    if not fcc_unit:
        return Attribution(), None
    c = adapter.classify(str(fcc_unit)) if adapter.has("classify") else None
    if not c or not c.get("unit"):
        return Attribution(), None
    a = Attribution(unit=c["unit"], shot=c.get("shot"), clip=c.get("clip"), season=int(c.get("season") or 1),
                    kind=c.get("unit_kind"), aliases=tuple(c.get("aliases") or ()))
    return a, c.get("clip")


def clip_aliases(fcc_unit: str | None) -> list[str]:
    """The names the project's tools give the same plan (the adapter's ``aliases``)."""
    a, _clip = attribution(fcc_unit)
    return list(a.aliases)


def unit_id_of(con, fcc_unit: str | None) -> int | None:
    """Look up (never create) the OpenMontage unit of an FCC unit: FCC records must not add empty units/shots to the
    shared hierarchy (review C4)."""
    a, _clip = attribution(fcc_unit)
    if not a.unit:
        return None
    r = con.execute("SELECT id FROM unit WHERE code=?", (a.unit,)).fetchone()
    return r[0] if r else None


def _place(con, fcc_unit: Any) -> tuple[int | None, int | None, str | None]:
    a, clip = attribution(fcc_unit if isinstance(fcc_unit, str) else None)
    uid = unit_id_of(con, fcc_unit if isinstance(fcc_unit, str) else None)
    sid = None
    if uid is not None and a.shot:
        r = con.execute("SELECT id FROM shot WHERE unit_id=? AND code=?", (uid, a.shot)).fetchone()
        sid = r[0] if r else None
    return uid, sid, clip


def _h(*parts: Any, n: int = 24) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:n]


def _sv(v: Any, limit: int = 400) -> Any:
    """A value SQLite can bind: scalars pass, anything else becomes truncated JSON text (review B3)."""
    if v is None or isinstance(v, (int, float)):
        return int(v) if isinstance(v, bool) else v
    s = v if isinstance(v, str) else json.dumps(v, default=str, ensure_ascii=False)
    return s[:limit]


def _str(v: Any) -> str | None:
    return None if v is None else str(_sv(v))


def _yaml(p: Path) -> Any:
    import yaml
    return yaml.safe_load(p.read_text(encoding="utf-8"))


def _issue(con, source: str, path: Path, line_no: int | None, raw: bytes | str, problem: str) -> None:
    rb = raw if isinstance(raw, bytes) else raw.encode()
    con.execute("INSERT OR IGNORE INTO fcc_ingest_issue (source, path, line_no, raw_sha256, problem, seen_at) "
                "VALUES (?,?,?,?,?,?)", (source, str(path), line_no, hashlib.sha256(rb).hexdigest(), problem[:400], db.now()))


class _record:
    """One record = one SAVEPOINT: a bad record is rolled back alone and becomes an ingest issue; the others ingest."""

    def __init__(self, con, source: str, path: Path, where: Any, raw: Any):
        self.con, self.source, self.path, self.where, self.raw = con, source, path, where, raw

    def __enter__(self):
        self.con.execute("SAVEPOINT fccrec")
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            self.con.execute("RELEASE fccrec")
            return False
        self.con.execute("ROLLBACK TO fccrec")
        self.con.execute("RELEASE fccrec")
        _issue(self.con, self.source, self.path, self.where if isinstance(self.where, int) else None,
               json.dumps(self.raw, default=str)[:2000] if not isinstance(self.raw, bytes) else self.raw,
               f"record skipped ({type(ev).__name__}: {ev})" + (f" at {self.where}" if self.where is not None else ""))
        return isinstance(ev, Exception)


def _norm_title(t: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", t.lower())[:8])


def discipline_of_dimension(dim: str | None) -> str | None:
    d = (dim or "").strip().lower()
    return DIMENSION_DISCIPLINE.get(d, d or None)


# --------------------------------------------------------------------------- entry point

def collect(con) -> dict[str, int]:
    out: dict[str, int] = {}
    for root in projects():
        with db.tx(con):
            pid = _project(con, root)
            parts = [("manifest", lambda: _manifest(con, pid, root)), ("events", lambda: _events(con, pid, root)),
                     ("gates", lambda: _gates(con, pid, root)), ("reviews", lambda: _reviews(con, pid, root)),
                     ("state", lambda: _states(con, pid, root)), ("owner_records", lambda: _owner_records(con, pid, root)),
                     ("defects", lambda: _derive_defects(con, pid) or 0), ("review_links", lambda: _link_reviews(con, pid) or 0)]
            for name, fn in parts:
                # one broken source never blocks the others, and is never silent: it becomes an ingest issue
                con.execute("SAVEPOINT fccpart")
                try:
                    out[name] = out.get(name, 0) + int(fn() or 0)
                    con.execute("RELEASE fccpart")
                except Exception as e:  # noqa: BLE001
                    con.execute("ROLLBACK TO fccpart")
                    con.execute("RELEASE fccpart")
                    _issue(con, f"fcc_{name}", root, None, f"{name}:{type(e).__name__}:{e}", f"{type(e).__name__}: {e}")
                    out[name + "_error"] = 1
    return out


def _earliest_record(root: Path) -> str | None:
    """Earliest timestamp FilmCrewCodex itself recorded (gate log, reviews, owner records, events)."""
    ts: list[str] = []
    for p in (root / "state/gates.jsonl", root / SPOOL):
        try:
            with p.open(encoding="utf-8") as fh:
                first = fh.readline()
            v = json.loads(first)
            ts.append(to_utc(v.get("at") or v.get("ts")) or "")
        except (OSError, ValueError, AttributeError):
            pass
    for p in list((root / "reviews").glob("*.json")) + list((root / ".fcc/owner").glob("*/*.json")):
        try:
            v = json.loads(p.read_text(encoding="utf-8"))
            ts.append(to_utc(v.get("captured_at") or v.get("issued_at")) or "")
        except (OSError, ValueError, AttributeError):
            pass
    ts = [t for t in ts if t]
    return min(ts) if ts else None


def _project(con, root: Path) -> int:
    pj, inst = {}, {}
    try:
        pj = json.loads((root / ".fcc/project.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    try:
        inst = json.loads((root / ".fcc/install.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    pj = pj if isinstance(pj, dict) else {}
    inst = inst if isinstance(inst, dict) else {}
    installed, basis = to_utc(inst.get("installed_at")), "recorded (install.json)"
    early = _earliest_record(root)
    if early and (not installed or early < installed):
        installed, basis = early, "derived (earliest FilmCrewCodex record)"
    if not installed:
        basis = None
    director = (pj.get("authority") or {}).get("director", "filmcrewcodex") if isinstance(pj.get("authority"), dict) else "filmcrewcodex"
    con.execute("INSERT INTO fcc_project (root, project_id, director, installed_at, installed_at_basis, fcc_version, "
                "updated_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(root) DO UPDATE SET project_id=excluded.project_id, "
                "director=excluded.director, fcc_version=excluded.fcc_version, updated_at=excluded.updated_at, "
                "installed_at=excluded.installed_at, installed_at_basis=excluded.installed_at_basis",
                (str(root.resolve()), _str(pj.get("project_id")), _str(director), installed, basis,
                 _str(inst.get("runtime_version")), db.now()))
    return con.execute("SELECT id FROM fcc_project WHERE root=?", (str(root.resolve()),)).fetchone()[0]


def _manifest(con, pid: int, root: Path) -> int:
    p = root / ".fcc/runtime/skills_manifest.json"
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(m, dict) or not isinstance(m.get("skills"), dict):
        _issue(con, "fcc_manifest", p, None, p.read_bytes(), "skills manifest is not an object with skills")
        return 0
    n = 0
    for name, s in m["skills"].items():
        if not isinstance(s, dict):
            continue
        with _record(con, "fcc_manifest", p, name, s):
            n += con.execute("INSERT OR IGNORE INTO fcc_skill_version (library_sha256, skill, skill_sha256, version, kind, "
                             "requires_json, requires_mode, fcc_version, first_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
                             (_str(m.get("library_sha256")), _str(name), _str(s.get("sha256")), _str(s.get("version")),
                              _str(s.get("kind")), json.dumps(s.get("requires") or []), _str(s.get("requires_mode")),
                              _str(m.get("fcc_version")), db.now())).rowcount
    # the project's installed library (requirements are looked up per project, review A11)
    con.execute("UPDATE fcc_project SET library_sha256=? WHERE id=?", (_str(m.get("library_sha256")), pid))
    return n


# --------------------------------------------------------------------------- events

REQUIRED_EVENT_FIELDS = ("event_id", "type", "ts")
# Only these fields are stored (privacy: an emitter that adds text, e.g. a prompt, never reaches the database).
EVENT_FIELDS = {"schema", "event_id", "type", "ts", "project_id", "session_id", "agent_id", "agent_type", "fcc_version",
                "library_sha256", "source", "start_source", "model", "chars", "origin", "command", "skill", "skill_plugin",
                "skill_sha256", "skill_version", "skill_kind", "known_skill", "invocation", "tool_use_id", "denied",
                "subagent_type", "packet", "tool", "gate", "unit", "capture", "args_chars",
                # FCC Jev events (jev.decision / jev.context): numbers and short labels only, never prompt or output text
                "feature", "mode", "outcome", "cached", "latency_ms", "input_tokens", "cost_usd", "questions", "images",
                "request_id", "escalation", "method", "skipped", "original_chars", "delivered_chars",
                "est_tokens_excluded", "est_tokens_would_exclude"}


def _read_log(con, source: str, path: Path):
    """Complete lines from the stored offset. A replaced or truncated file (different inode or first line) is read
    again from the start (ids deduplicate) and recorded as an issue (review B5). Yields (offset, raw)."""
    st = db.get_state(con, source, str(path))
    stat = path.stat()
    with path.open("rb") as fh:
        head = fh.readline()
    ident = json.dumps({"ino": stat.st_ino, "head": hashlib.sha256(head).hexdigest()[:16]})
    off = st["offset"] if st and st["offset"] is not None else 0
    if st and st["digest"] and st["digest"] != ident and off:
        _issue(con, source, path, None, f"replaced:{ident}", "log replaced or truncated since the last sync; re-read from the start")
        off = 0
    if off > stat.st_size:
        _issue(con, source, path, None, f"shrunk:{ident}:{stat.st_size}", "log shorter than the stored offset; re-read from the start")
        off = 0
    items = []
    with path.open("rb") as fh:
        fh.seek(off)
        for raw in fh:
            if not raw.endswith(b"\n"):
                break                                  # a line still being written: read it next time
            items.append((off, raw))
            off += len(raw)
    return items, off, ident


def _events(con, pid: int, root: Path) -> int:
    path = root / SPOOL
    if not path.is_file():
        return 0
    items, end, ident = _read_log(con, "fcc_events", path)
    n = 0
    for off, raw in items:
        with _record(con, "fcc_events", path, off, raw):
            n += _event(con, pid, path, raw, off)
    db.set_state(con, "fcc_events", str(path), offset=end, digest=ident)
    return n


def _event(con, pid: int, path: Path, raw: bytes, off: int | None = None) -> int:
    try:
        e = json.loads(raw)
    except ValueError:
        _issue(con, "fcc_events", path, off, raw, "malformed JSON")
        return 0
    if not isinstance(e, dict) or e.get("schema") != EVENT_SCHEMA:
        _issue(con, "fcc_events", path, off, raw, f"unsupported schema {e.get('schema') if isinstance(e, dict) else type(e).__name__}")
        return 0
    missing = [k for k in REQUIRED_EVENT_FIELDS if not e.get(k)]
    if missing:
        _issue(con, "fcc_events", path, off, raw, f"missing fields {missing}")
        return 0
    e = {k: _sv(v) for k, v in e.items() if k in EVENT_FIELDS}
    ts = to_utc(str(e["ts"]))
    if not ts:
        _issue(con, "fcc_events", path, off, raw, "unreadable timestamp")
        return 0
    unit = _str(e.get("unit"))
    uid, sid, _clip = _place(con, unit)
    cur = con.execute(
        "INSERT OR IGNORE INTO fcc_event (event_id, fcc_project_id, type, ts, session_id, agent_id, agent_type, skill, "
        "skill_sha256, skill_version, skill_kind, invocation, tool_use_id, packet, gate, tool, denied, fcc_unit, unit_id, "
        "shot_id, start_source, fcc_version, library_sha256, payload_json, ingested_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (_str(e["event_id"]), pid, _str(e["type"]), ts, _str(e.get("session_id")), _str(e.get("agent_id")),
         _str(e.get("agent_type")), _str(e.get("skill")), _str(e.get("skill_sha256")), _str(e.get("skill_version")),
         _str(e.get("skill_kind")), _str(e.get("invocation")), _str(e.get("tool_use_id")), _str(e.get("packet")),
         _str(e.get("gate")), _str(e.get("tool")), None if e.get("denied") is None else int(bool(e.get("denied"))),
         unit, uid, sid, _str(e.get("start_source")), _str(e.get("fcc_version")), _str(e.get("library_sha256")),
         json.dumps(e, sort_keys=True), db.now()))
    return cur.rowcount


# --------------------------------------------------------------------------- gate log

def _gates(con, pid: int, root: Path) -> int:
    try:
        gl = json.loads((root / ".fcc/project.json").read_text(encoding="utf-8")).get("gate_log") or "state/gates.jsonl"
    except (OSError, ValueError, AttributeError):
        gl = "state/gates.jsonl"
    path = root / str(gl)
    if not path.is_file():
        return 0
    items, end, ident = _read_log(con, "fcc_gates", path)
    n = 0
    for off, raw in items:
        with _record(con, "fcc_gates", path, off, raw):
            try:
                g = json.loads(raw)
            except ValueError:
                _issue(con, "fcc_gates", path, off, raw, "malformed JSON")
                continue
            at = to_utc(str(g.get("at"))) if isinstance(g, dict) and g.get("at") else None
            if not isinstance(g, dict) or not at:
                _issue(con, "fcc_gates", path, off, raw, "not a gate record or unreadable time")
                continue
            unit = _str(g.get("unit")) or None
            uid, sid, clip = _place(con, unit)
            allowed = bool(g.get("allowed"))
            gate = _str(g.get("gate"))
            cat = "allowed" if allowed else GATE_CATEGORY.get(str(gate), "other")
            n += con.execute(
                "INSERT OR IGNORE INTO fcc_gate (natural_key, fcc_project_id, at, gate, allowed, capability, fcc_unit, "
                "unit_id, shot_id, clip, estimate, authority, stage, reasons, session_id, tool, category) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"{pid}:{hashlib.sha256(raw).hexdigest()[:32]}", pid, at, gate, int(allowed),
                 _str(g.get("capability")) or None, unit, uid, sid, clip,
                 g.get("estimate") if isinstance(g.get("estimate"), (int, float)) else None, _str(g.get("authority")) or None,
                 _str(g.get("stage")), _sv(g.get("reasons") or [], 2000), _str(g.get("session")), _str(g.get("tool")),
                 cat)).rowcount
    db.set_state(con, "fcc_gates", str(path), offset=end, digest=ident)
    return n


# --------------------------------------------------------------------------- reviews and findings

def parse_review(text: str) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Dimension verdicts and finding lines (fcc-findings format: `F<n> | item | evidence | … origin=… | fix=…`)."""
    dims: dict[str, str] = {}
    findings: list[dict[str, Any]] = []
    cur, cur_v = None, None
    for line in text.splitlines():
        m = _DIM.match(line)
        if m:
            cur, cur_v = m.group(1).strip().lower(), m.group(2)
            dims[cur] = cur_v
            continue
        if line.startswith("## "):
            cur, cur_v = None, None
            continue
        f = _FIND.match(line)
        if not f:
            continue
        parts = [p.strip() for p in f.group(2).split("|")]
        origin = next((p.split("=", 1)[1].strip() for p in parts if p.startswith("origin=")), None)
        fix = next((p.split("=", 1)[1].strip() for p in parts if p.startswith("fix=")), None)
        cls = f"F{f.group(1)}"
        findings.append({"class": cls, "blocking": cls in ("F1", "F2", "F3"), "title": parts[0] if parts else "",
                         "rules": sorted(set(_RULE.findall(line))), "origin": origin, "fix": fix,
                         "dimension": cur, "dimension_verdict": cur_v, "text": line})
    return dims, findings


def defect_key(pid: int, fcc_unit: str | None, f: dict[str, Any]) -> str:
    """Item + rule (fcc-findings rule 5): the cited rule and the item (first title words), else dimension + title.
    Conservative: two reviewers who word the same item differently stay two defects (under-merging, documented)."""
    title = _norm_title(f.get("title") or "")
    basis = f"{f['rules'][0]}:{' '.join(title.split()[:4])}" if f.get("rules") else f"{f.get('dimension')}:{title}"
    return "d:" + _h(pid, fcc_unit, basis)


def _ledger_shas(root: Path) -> set[str]:
    p = root / ".fcc/ledger/reviews.jsonl"
    out: set[str] = set()
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                v = json.loads(line)
            except ValueError:
                continue
            if isinstance(v, dict) and isinstance(v.get("record_sha256"), str):
                out.add(v["record_sha256"])
    return out


def _reviews(con, pid: int, root: Path) -> int:
    rdir = root / "reviews"
    if not rdir.is_dir():
        return 0
    shas = _ledger_shas(root)
    n = 0
    for meta_p in sorted(rdir.glob("*.json")):
        with _record(con, "fcc_reviews", meta_p, None, meta_p.name):
            try:
                meta = json.loads(meta_p.read_text(encoding="utf-8"))
            except ValueError:
                _issue(con, "fcc_reviews", meta_p, None, meta_p.read_bytes(), "malformed review record")
                continue
            if not isinstance(meta, dict) or meta.get("schema") != "fcc.review_record@1":
                continue
            rec = meta.get("record")
            md = root / str(rec) if isinstance(rec, str) else meta_p.with_suffix(".md")
            if not md.is_file():
                _issue(con, "fcc_reviews", meta_p, None, meta_p.read_bytes(), f"review text {md.name} missing")
                continue
            key = f"{pid}:{_str(meta.get('packet'))}:{_str(meta.get('record_sha256'))}"
            if con.execute("SELECT 1 FROM fcc_review WHERE natural_key=?", (key,)).fetchone():
                continue
            dims, findings = parse_review(md.read_text(encoding="utf-8"))
            unit = _str(meta.get("unit"))
            uid, sid, clip = _place(con, unit)
            con.execute("INSERT INTO fcc_review (natural_key, fcc_project_id, packet, captured_at, fcc_unit, unit_id, "
                        "shot_id, clip, verdict, blocking, dimensions_json, n_findings, record_path, in_ledger) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (key, pid, _str(meta.get("packet")), to_utc(_str(meta.get("captured_at"))), unit, uid, sid, clip,
                         _str(meta.get("verdict")), meta.get("blocking") if isinstance(meta.get("blocking"), int) else None,
                         json.dumps(dims), len(findings), str(md.relative_to(root)), int(meta.get("record_sha256") in shas)))
            for i, f in enumerate(findings):
                con.execute("INSERT INTO fcc_finding (natural_key, review_key, seq, dimension, dimension_verdict, discipline, "
                            "class, blocking, title, rule_ids, origin, fix, defect_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (f"{key}:{i}", key, i, f["dimension"], f["dimension_verdict"],
                             discipline_of_dimension(f["dimension"]), f["class"], int(f["blocking"]), f["title"][:300],
                             ",".join(f["rules"]) or None, f["origin"], (f["fix"] or "")[:500] or None,
                             defect_key(pid, unit, f)))
            n += 1
    return n


# --------------------------------------------------------------------------- production state

def _state_files(root: Path) -> list[Path]:
    try:
        pattern = (json.loads((root / ".fcc/project.json").read_text(encoding="utf-8")).get("roles") or {}).get("state")
    except (OSError, ValueError, AttributeError):
        pattern = None
    files = sorted(root.glob(pattern)) if isinstance(pattern, str) and pattern else []
    if (root / "state/production.yaml").is_file() and root / "state/production.yaml" not in files:
        files.append(root / "state/production.yaml")
    return files


def _states(con, pid: int, root: Path) -> int:
    from ..sources.pipeline import changed, mark
    n = 0
    director = con.execute("SELECT director FROM fcc_project WHERE id=?", (pid,)).fetchone()[0]
    for f in _state_files(root):
        if not changed(con, "fcc_state", f):
            continue
        try:
            st = _yaml(f) or {}
        except Exception as e:  # noqa: BLE001
            _issue(con, "fcc_state", f, None, f.read_bytes(), f"unreadable state: {type(e).__name__}")
            continue
        if not isinstance(st, dict):
            _issue(con, "fcc_state", f, None, f.read_bytes(), "state is not a mapping")
            continue
        rel = str(f.relative_to(root))
        lst = lambda k: st.get(k) if isinstance(st.get(k), list) else []  # noqa: E731
        n += _decisions(con, pid, lst("decisions_applied"), f)
        n += _corrections(con, pid, lst("open_corrections"), f, rel)
        n += _questions(con, pid, lst("open_questions"), director, f, rel)
        n += _instructions(con, pid, lst("owner_interventions"), f)
        mark(con, "fcc_state", f)
    return n


def _decisions(con, pid: int, items: Iterable[Any], f: Path) -> int:
    n = 0
    for i, d in enumerate(items):
        if not isinstance(d, dict):
            continue
        with _record(con, "fcc_state", f, i, d):
            text = str(d.get("decision") or "")
            key = f"{pid}:" + (_str(d["id"]) if d.get("id") else _h(d.get("date"), d.get("unit"), text[:160]))
            unit = _str(d.get("unit"))
            uid, sid, clip = _place(con, unit)
            skills = d.get("skills")
            skills_s = skills if isinstance(skills, str) else ",".join(str(x) for x in (skills or []) if x) if isinstance(skills, list) else ""
            first = re.findall(r"fcc-[a-z0-9-]+", skills_s or "")
            grounds = " ".join(str(d.get(k) or "") for k in ("decision", "why", "rationale", "evidence"))
            refs = sorted({f"{m.group(1)}|{(m.group(2) or '').strip()}|F{m.group(3)}" for m in _FINDING_REF.finditer(grounds)})
            n += con.execute(
                "INSERT INTO fcc_decision (natural_key, fcc_project_id, decision_id, decided_on, fcc_unit, unit_id, shot_id, "
                "clip, discipline, skills, summary, supersedes, has_alternatives, has_evidence, has_rationale, delegation, "
                "finding_refs, first_seen_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(natural_key) DO UPDATE SET "
                "finding_refs=excluded.finding_refs, summary=excluded.summary, skills=excluded.skills, "
                "discipline=excluded.discipline, has_alternatives=excluded.has_alternatives, "
                "has_evidence=excluded.has_evidence, has_rationale=excluded.has_rationale",
                (key, pid, _str(d.get("id")), _str(d.get("date")) or None, unit, uid, sid, clip,
                 first[0][4:] if first else None, skills_s or None, text[:300], _str(d.get("supersedes")) or None,
                 int(bool(d.get("alternatives"))), int(bool(d.get("evidence"))), int(bool(d.get("rationale") or d.get("why"))),
                 _str(d.get("delegation")), ";".join(refs) or None, db.now())).rowcount
    return n


def correction_outcome(c: dict) -> tuple[str, str]:
    """Outcome of a correction from its own record. Success needs validation evidence: only `revalidated` (or a later
    passing review, applied in _derive_defects) confirms. 'No defect' only from a recorded resolution or a note that
    starts with it (review A8: no free-text PASS heuristics)."""
    status = str(c.get("status") or "").lower()
    res = str(c.get("resolution") or "").strip().lower()
    note = str(c.get("note") or "").strip().lower()
    if res in ("no-defect", "no_defect", "no defect"):
        return "no_defect", "recorded"
    if note.startswith("no defect"):
        return "no_defect", "inferred"
    if status == "revalidated":
        return "confirmed", "recorded"
    if status == "failed":
        return "failed", "recorded"
    if status == "escalated":
        return "escalated", "recorded"
    if status == "closed":
        return "unconfirmed", "derived"
    return "open", "recorded"


def _seen_in_file(con, table: str, pid: int, rel: str, keys: set[str], extra: str = "") -> None:
    """Rows read from this state file earlier but no longer in it: removed=1 (review A16); back again: removed=0."""
    rows = con.execute(f"SELECT natural_key FROM {table} WHERE fcc_project_id=? AND state_path=?{extra}", (pid, rel)).fetchall()
    for (k,) in rows:
        con.execute(f"UPDATE {table} SET removed=? WHERE natural_key=?", (0 if k in keys else 1, k))


def _corrections(con, pid: int, items: Iterable[Any], f: Path, rel: str) -> int:
    n = 0
    now = db.now()
    seen: set[str] = set()
    for i, c in enumerate(items):
        if not isinstance(c, dict) or not c.get("id"):
            continue
        with _record(con, "fcc_state", f, i, c):
            cid = _str(c["id"])
            key = f"{pid}:{cid}"
            origin = _str(c.get("origin"))
            if origin not in ORIGIN_DISCIPLINE:
                # the FCC state validator rejects this too; analytics keeps the record and makes the defect visible
                _issue(con, "fcc_state_quality", f, None, f"{cid}:{origin}",
                       f"correction {cid}: origin {origin!r} is not in the FCC defect-origin taxonomy")
            unit = _str(c.get("unit"))
            uid, sid, clip = _place(con, unit)
            outcome, basis = correction_outcome(c)
            text = " ".join(str(c.get(k) or "") for k in ("finding", "note", "correction"))
            packets = sorted(set(_PACKET_REF.findall(text)))
            tried = c.get("tried") if isinstance(c.get("tried"), list) else []
            attempts = c.get("attempt") if isinstance(c.get("attempt"), int) else (len(tried) or None)
            n += con.execute(
                "INSERT INTO fcc_correction (natural_key, fcc_project_id, correction_id, fcc_unit, unit_id, shot_id, clip, "
                "origin, discipline, artifact, finding, correction, status, resolution, attempts, linked_reviews, outcome, "
                "outcome_basis, state_path, removed, first_seen_at, last_seen_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?) "
                "ON CONFLICT(natural_key) DO UPDATE SET status=excluded.status, resolution=excluded.resolution, "
                "attempts=excluded.attempts, linked_reviews=excluded.linked_reviews, outcome=excluded.outcome, "
                "outcome_basis=excluded.outcome_basis, finding=excluded.finding, correction=excluded.correction, "
                "state_path=excluded.state_path, removed=0, last_seen_at=excluded.last_seen_at",
                (key, pid, cid, unit, uid, sid, clip, origin, ORIGIN_DISCIPLINE.get(str(origin)),
                 _str(c.get("artifact")) or "", (_str(c.get("finding")) or "")[:600], (_str(c.get("correction")) or "")[:600],
                 _str(c.get("status")), _str(c.get("resolution")), attempts, ",".join(packets) or None, outcome, basis,
                 rel, now, now)).rowcount
            con.execute("INSERT OR IGNORE INTO fcc_correction_status (natural_key, status, first_observed_at) VALUES (?,?,?)",
                        (key, _str(c.get("status")), now))
            seen.add(key)
    _seen_in_file(con, "fcc_correction", pid, rel, seen)
    return n


def classify_escalation(q: dict, director: str | None) -> tuple[str, str, str]:
    """(classification, reason, rule). Only reserved decisions belong to the owner (FCC ADR-0029)."""
    from_basis = str(q.get("reserved_basis") or "").strip().lower()
    to = str(q.get("to") or "").strip().lower()
    if from_basis in RESERVED_REASON:
        return "required", RESERVED_REASON[from_basis], f"reserved_basis={from_basis}"
    if director in (None, "", "filmcrewcodex") and (to == "director" or not from_basis):
        return "avoidable", "unnecessary escalation", "production question without a reserved basis while FilmCrewCodex directs"
    return "unclassified", "other", "external director or unknown basis"


def _questions(con, pid: int, items: Iterable[Any], director: str | None, f: Path, rel: str) -> int:
    n = 0
    seen: set[str] = set()
    for i, q in enumerate(items):
        if not isinstance(q, dict):
            continue
        with _record(con, "fcc_state", f, i, q):
            key = f"{pid}:q:" + (_str(q.get("id")) or _h(q.get("question"), f))
            cls, reason, rule = classify_escalation(q, director)
            unit = _str(q.get("unit"))
            uid, _sid, _clip = _place(con, unit)
            n += con.execute(
                "INSERT INTO fcc_intervention (natural_key, fcc_project_id, kind, at, fcc_unit, unit_id, reason, reserved_basis, "
                "classification, classification_rule, status, ref, summary, state_path, removed) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0) "
                "ON CONFLICT(natural_key) DO UPDATE SET status=excluded.status, classification=excluded.classification, "
                "reason=excluded.reason, classification_rule=excluded.classification_rule, "
                "reserved_basis=excluded.reserved_basis, removed=0",
                (key, pid, "escalation", to_utc(_str(q.get("asked") or q.get("date") or "")), unit, uid, reason,
                 _str(q.get("reserved_basis")), cls, rule, _str(q.get("status", "open")), _str(q.get("id")),
                 (_str(q.get("question")) or "")[:300], rel)).rowcount
            seen.add(key)
    _seen_in_file(con, "fcc_intervention", pid, rel, seen, " AND kind='escalation'")
    return n


def _instructions(con, pid: int, items: Iterable[Any], f: Path) -> int:
    n = 0
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        with _record(con, "fcc_state", f, i, it):
            key = f"{pid}:i:" + _h(it.get("at"), str(it.get("what"))[:200], f)
            cls = it.get("class") if it.get("class") in ("required", "avoidable") else "unclassified"
            n += con.execute(
                "INSERT OR IGNORE INTO fcc_intervention (natural_key, fcc_project_id, kind, at, fcc_unit, unit_id, reason, "
                "reserved_basis, classification, classification_rule, status, ref, summary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, pid, "owner_instruction", to_utc(_str(it.get("at")) or ""), _str(it.get("unit")), None,
                 _str(it.get("reason")) or "owner instruction", None, cls,
                 "recorded class" if cls != "unclassified" else "not classified in the record",
                 None, None, (_str(it.get("what")) or "")[:300])).rowcount
    return n


def _owner_records(con, pid: int, root: Path) -> int:
    n = 0
    for p in sorted((root / ".fcc/owner").glob("*/*.json")):
        if not Path(str(p) + ".sig").exists():
            continue                     # unsigned drafts are not owner actions
        with _record(con, "fcc_owner", p, None, p.name):
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            kind = r.get("type")
            subj = r.get("subject") if isinstance(r.get("subject"), dict) else {}
            sub = subj.get("kind")
            reason = {"delegation": "budget authorization", "revocation": "authorization change",
                      "consent": "consent or rights"}.get(kind) or {
                "config": "configuration authorization", "reference_frame": "reference approval (owner lock mode)",
                "inputs": "reference approval (owner lock mode)", "reconciliation": "budget authorization"}.get(sub, "owner approval")
            if isinstance(subj.get("units"), list):      # one approval covering several units (FCC ADR-0031)
                units = [u for u in (_str(x) for x in subj["units"]) if u]
                unit = None
            else:
                unit = _str(subj.get("unit"))
                unit = None if unit == "CONFIG" else unit
                units = [unit] if unit else []
            n += con.execute(
                "INSERT OR IGNORE INTO fcc_intervention (natural_key, fcc_project_id, kind, at, fcc_unit, unit_id, reason, "
                "reserved_basis, classification, classification_rule, status, ref, summary, fcc_units) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"{pid}:o:{_str(r.get('id'))}", pid, "owner_record", to_utc(_str(r.get("issued_at"))), unit,
                 _place(con, unit)[0] if unit else None, reason, None, "required",
                 "signed owner record (reserved by the authority model)", "signed", _str(r.get("id")),
                 (_str(r.get("statement")) or "")[:300], json.dumps(units) if units else None)).rowcount
    return n


# --------------------------------------------------------------------------- derived: defects, review links

SIMULATED_ATTEMPT = "(COALESCE(a.external_id, '') LIKE 'fake-%' OR COALESCE(a.natural_key, '') LIKE '%fake-%')"


def first_paid(con, fcc_unit: str | None) -> str | None:
    """First real paid attempt of the plan (any OpenMontage clip name of it); simulated attempts excluded."""
    clips = clip_aliases(fcc_unit)
    uid = unit_id_of(con, fcc_unit)
    if uid is None or not clips:
        return None
    ph = ",".join("?" * len(PAID_PROVIDERS_EXCLUDED))
    cl = ",".join("?" * len(clips))
    r = con.execute(f"SELECT MIN(COALESCE(a.started_at, a.finished_at)) FROM attempt a WHERE a.unit_id=? AND a.clip IN ({cl}) "
                    f"AND a.provider NOT IN ({ph}) AND NOT {SIMULATED_ATTEMPT}",
                    (uid, *clips, *PAID_PROVIDERS_EXCLUDED)).fetchone()
    return r[0]


def _before_paid(fp: str | None, detected: str | None, upper_bound: str | None) -> int | None:
    """1 before the first paid attempt, 0 after, NULL when there is no paid attempt to compare with or the time is
    unknown (review A1). An upper bound before fp still proves 'before'; after fp it proves nothing."""
    if not fp:
        return None
    if detected:
        return int(detected < fp)
    if upper_bound and upper_bound < fp:
        return 1
    return None


def _derive_defects(con, pid: int) -> None:
    """Rebuild this project's defect index from findings, corrections, decisions and later reviews (idempotent)."""
    con.execute("DELETE FROM fcc_defect WHERE fcc_project_id=?", (pid,))
    corr = {r["natural_key"]: dict(r) for r in con.execute("SELECT * FROM fcc_correction WHERE fcc_project_id=? AND removed=0",
                                                            (pid,))}
    # corrections citing "review <packet> [<dimension>] F<n>" → the best-matching finding (several corrections may
    # address one finding: all are kept, the defect takes the best outcome, review A6)
    linked: dict[str, list[str]] = defaultdict(list)
    for ck, c in corr.items():
        ftext = c["finding"] or ""
        words = set(re.findall(r"[a-z0-9]{3,}", ftext.lower()))
        for m in re.finditer(r"\breview\s+([0-9A-Za-z][\w.\-]*-plan-\d+)\s+(?:([a-z][a-z ]*?)\s+)?F([1-5])\b", ftext):
            packet, dim, cls = m.group(1), (m.group(2) or "").strip() or None, f"F{m.group(3)}"
            cands = [tuple(x) for x in con.execute(
                "SELECT f.defect_key, f.title, f.dimension FROM fcc_finding f JOIN fcc_review r ON r.natural_key=f.review_key "
                "WHERE r.fcc_project_id=? AND r.packet=? AND f.class=?", (pid, packet, cls))]
            if dim:
                cands = [x for x in cands if (x[2] or "") == dim] or cands
            if cands:
                best = max(cands, key=lambda x: len(words & set(re.findall(r"[a-z0-9]{3,}", (x[1] or "").lower()))))
                if ck not in linked[best[0]]:
                    linked[best[0]].append(ck)
    by_decision: dict[str, str] = {}
    for dk, refs in con.execute("SELECT natural_key, finding_refs FROM fcc_decision WHERE fcc_project_id=? AND "
                                "finding_refs IS NOT NULL ORDER BY decided_on", (pid,)).fetchall():
        for ref in refs.split(";"):
            packet, dim, cls = ref.split("|")
            for f in con.execute("SELECT f.defect_key FROM fcc_finding f JOIN fcc_review r ON r.natural_key=f.review_key "
                                 "WHERE r.fcc_project_id=? AND r.packet=? AND f.class=? AND (?='' OR f.dimension=?)",
                                 (pid, packet, cls, dim, dim)):
                by_decision.setdefault(f[0], dk)

    def later_pass(dkey: str) -> str | None:
        """A later review of the same unit passes the finding's dimension and does not report the defect again."""
        f0 = con.execute("SELECT f.dimension, r.captured_at, r.fcc_unit FROM fcc_finding f JOIN fcc_review r ON "
                         "r.natural_key=f.review_key WHERE f.defect_key=? ORDER BY r.captured_at LIMIT 1", (dkey,)).fetchone()
        if not f0 or not f0[0] or not f0[1]:
            return None
        for rk, packet, dims in con.execute("SELECT natural_key, packet, dimensions_json FROM fcc_review WHERE "
                                            "fcc_project_id=? AND fcc_unit=? AND captured_at > ? ORDER BY captured_at",
                                            (pid, f0[2], f0[1])).fetchall():
            if json.loads(dims or "{}").get(f0[0]) == "PASS" and not con.execute(
                    "SELECT 1 FROM fcc_finding WHERE review_key=? AND defect_key=?", (rk, dkey)).fetchone():
                return packet
        return None

    # corrections left open/applied whose finding a later review no longer reports: confirmed by that review
    for dkey, cks in linked.items():
        p = later_pass(dkey)
        for ck in cks:
            c = corr[ck]
            if p and c["outcome"] in ("open", "unconfirmed"):
                basis = f"derived: later review {p} passes the dimension"
                con.execute("UPDATE fcc_correction SET outcome='confirmed', outcome_basis=? WHERE natural_key=?", (basis, ck))
                c["outcome"], c["outcome_basis"] = "confirmed", basis

    def resolved_at(ck: str) -> str | None:
        c = corr[ck]
        if c["outcome"] in ("open",):
            return None
        r = con.execute("SELECT first_observed_at FROM fcc_correction_status WHERE natural_key=? AND status=?",
                        (ck, c["status"])).fetchone()
        return r[0] if r else None

    rank = {"confirmed": 0, "no_defect": 1, "unconfirmed": 2, "failed": 3, "escalated": 3, "open": 4}
    rows = con.execute(
        "SELECT f.defect_key, MIN(f.class) cls, COUNT(*) n, MIN(r.captured_at) first, r.fcc_unit, r.unit_id, r.shot_id, "
        "r.clip, f.discipline, f.origin, f.title, f.rule_ids, GROUP_CATALOG.titles titles FROM fcc_finding f "
        "JOIN fcc_review r ON r.natural_key=f.review_key "
        "JOIN (SELECT defect_key dk, GROUP_CONCAT(title, ' ') titles FROM fcc_finding GROUP BY defect_key) GROUP_CATALOG "
        "ON GROUP_CATALOG.dk=f.defect_key WHERE r.fcc_project_id=? GROUP BY f.defect_key", (pid,)).fetchall()
    for d in rows:
        cls = d["cls"]
        cks = sorted(linked.get(d["defect_key"], []), key=lambda k: rank.get(corr[k]["outcome"], 9))
        best = corr[cks[0]] if cks else None
        text = (d["titles"] or "").lower()
        later = later_pass(d["defect_key"]) if cls in ("F1", "F2", "F3") else None
        resolution, resolved = None, None
        if cls == "F5":
            classification, basis = "subjective", "recorded"
        elif cls == "F4":
            classification, basis = ("intentional", "inferred") if re.search(r"\b(declared|intended|intentional)\b", text) \
                else ("recommendation", "recorded")
        elif best and best["outcome"] == "no_defect":
            classification, basis = "false_positive", best["outcome_basis"]
            resolution, resolved = "no_defect", resolved_at(cks[0])
        elif best and best["outcome"] == "confirmed":
            classification, basis = "confirmed", best["outcome_basis"]
            resolution, resolved = "corrected", resolved_at(cks[0])
        elif later:
            classification, basis = "confirmed", f"derived: later review {later} passes the dimension"
            resolution = "later_review_pass"
        elif best and best["outcome"] == "unconfirmed":
            classification, basis = "acted_on", best["outcome_basis"]
            resolution = "closed_without_validation"
        elif best:
            classification, basis = "unresolved", best["outcome_basis"]
        elif d["defect_key"] in by_decision:
            classification, basis = "acted_on", "inferred (a decision cites it in its grounds)"
            resolution = "decision"
        else:
            classification, basis = "suspected", "derived"
        before = _before_paid(first_paid(con, d["fcc_unit"]), d["first"], None)
        con.execute("INSERT INTO fcc_defect (defect_key, fcc_project_id, fcc_unit, unit_id, shot_id, clip, discipline, origin, "
                    "title, rule_ids, max_class, classification, classification_basis, first_detected_at, first_observed_at, "
                    "detection_stage, detected_before_paid, n_detections, correction_key, decision_key, resolution, resolved_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (d["defect_key"], pid, d["fcc_unit"], unit_id_of(con, d["fcc_unit"]), d["shot_id"], d["clip"],
                     d["discipline"], d["origin"], d["title"], d["rule_ids"], cls, classification, basis, d["first"],
                     d["first"], "independent_review", before, d["n"], ",".join(cks) or None,
                     by_decision.get(d["defect_key"]) if not cks else None, resolution, resolved))
    # corrections that no review finding explains: defects found by the author or a validator; the records carry no
    # detection time, so first_detected_at stays NULL and the first observation is only an upper bound (review A1/A10)
    linked_corr = {ck for cks in linked.values() for ck in cks}
    for ck, c in corr.items():
        if ck in linked_corr:
            continue
        o = c["outcome"]
        classification = {"no_defect": "false_positive", "confirmed": "confirmed", "unconfirmed": "acted_on"}.get(o, "unresolved")
        before = _before_paid(first_paid(con, c["fcc_unit"]), None, c["first_seen_at"])
        con.execute("INSERT INTO fcc_defect (defect_key, fcc_project_id, fcc_unit, unit_id, shot_id, clip, discipline, origin, "
                    "title, rule_ids, max_class, classification, classification_basis, first_detected_at, first_observed_at, "
                    "detection_stage, detected_before_paid, n_detections, correction_key, decision_key, resolution, resolved_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("c:" + _h(ck), pid, c["fcc_unit"], unit_id_of(con, c["fcc_unit"]), c["shot_id"], c["clip"],
                     c["discipline"], c["origin"], (c["finding"] or c["correction_id"])[:300], None, None, classification,
                     c["outcome_basis"], None, c["first_seen_at"], "author_or_validator", before, 1, ck, None,
                     {"no_defect": "no_defect", "confirmed": "corrected", "unconfirmed": "closed_without_validation"}.get(o),
                     resolved_at(ck)))


def _link_reviews(con, pid: int) -> None:
    """Review duration: agent.requested → agent.stopped (hook events) — the Agent tool call itself returns at once for
    a background reviewer (review A2); else the reviewer transcript's first-to-last message. Tokens: the reviewer's
    own transcript (agent id from agent.stopped)."""
    for r in con.execute("SELECT natural_key, packet FROM fcc_review WHERE fcc_project_id=?", (pid,)).fetchall():
        req = con.execute("SELECT ts FROM fcc_event WHERE fcc_project_id=? AND type='agent.requested' AND packet=? "
                          "ORDER BY ts LIMIT 1", (pid, r["packet"])).fetchone()
        stop = con.execute("SELECT ts, agent_id FROM fcc_event WHERE fcc_project_id=? AND type='agent.stopped' AND packet=? "
                           "ORDER BY ts DESC LIMIT 1", (pid, r["packet"])).fetchone()
        dur = basis = tin = tout = tb = None
        if req and stop and stop[0] >= req[0]:
            dur, basis = secs_between(req[0], stop[0]), "actual (hook events)"
        if stop and stop[1]:
            u = con.execute("SELECT SUM(COALESCE(input_tokens,0)+COALESCE(cache_read_tokens,0)+COALESCE(cache_creation_tokens,0)), "
                            "SUM(output_tokens), COUNT(*), MIN(ts), MAX(ts) FROM claude_usage WHERE agent_file=?",
                            (f"agent-{stop[1]}",)).fetchone()
            if u and u[2]:
                tin, tout, tb = u[0], u[1], "actual"
                if dur is None and u[3] and u[4]:
                    dur, basis = secs_between(u[3], u[4]), "approximate (reviewer transcript, first to last message)"
        con.execute("UPDATE fcc_review SET agent_id=?, duration_s=?, duration_basis=?, tokens_in=?, tokens_out=?, "
                    "tokens_basis=? WHERE natural_key=?",
                    (stop[1] if stop else None, dur, basis, tin, tout, tb, r["natural_key"]))
