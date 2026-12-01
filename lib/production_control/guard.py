"""The execution-boundary guard for paid operations in controlled projects (ADR-0019…0024).

``authorize(tool, inputs, ctx)`` decides and reserves; ``settle(decision, result | exc)`` records the outcome. Every
mandatory check fails closed: anything missing, unreadable, unverifiable or ambiguous refuses the paid call.

Checks, in order: mode → project and configuration → trust anchor → owner-approved configuration (bindings and
project bytes) → unit → operation and its binding → authority (newest covering delegation, remembered records,
permanent revocation/supersession, expiry) → input locks and content hashes → independent review (when the
delegation requires it) → consent → idempotency / duplicate / unknown-status → retry limit → budget.
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import contract
from .contract import Record, approval_artifacts, approval_covers, budgets_of, canonical_json, glob_match, iso, \
    now_utc, parse_time, sha256_bytes, sha256_file
from .policy import ConfigError, ControlledProject, MachinePolicy, attribute_project, load_project, \
    machine_policy, resolve_anchor
from .store import Store, StoreError

CONTEXT_KEY = "production"   # inputs["production"] = {unit, project_root?, authority?, attempt?, stage?, skill?}

DEFAULT_OPERATIONS = {
    "video_generation": "generation.video.submit",
    "image_generation": "generation.image.submit",
    "tts": "generation.audio.voice",
    "voice_design": "generation.audio.voice",
    "voice_conversion": "generation.audio.voice",
    "realtime_audio": "generation.audio.voice",
    "music_generation": "generation.audio.music",
    "sound_effects": "generation.audio.sfx",
    "avatar": "generation.avatar",
    "lip_sync": "generation.lipsync",
    "enhancement": "enhance.paid",
    "analysis": "analysis.external",
    "3d_asset_generation": "generation.asset3d",
}
DEFAULT_INPUT_EXCLUDE = {"output_path", "output_dir", "output", "jobs_ledger", "job_path", "ledger", "shot_plan",
                         "scene_pack", "project_dir", "cache_dir", "workdir", "work_dir", CONTEXT_KEY}
DEFAULT_REQUIRES = ["authorization", "reference_lock", "budget", "retry_limit"]


@dataclass
class Decision:
    allowed: bool
    gate: str = ""
    reasons: list[str] = field(default_factory=list)
    mode: str = "standalone"
    tool: str = ""
    project_id: str = ""
    project_root: str = ""
    unit: str = ""
    operation: str = ""
    authority: str = ""
    resource: str = ""
    estimate: float = 0.0
    op_id: str = ""
    op_key: str = ""
    resume: bool = False
    insecure_test: bool = False
    details: dict[str, Any] = field(default_factory=dict)
    store_path: str = ""

    def text(self) -> str:
        head = "allowed" if self.allowed else "REFUSED"
        s = f"OpenMontage production control {head} ({self.gate or 'ok'}) for {self.tool}"
        if self.operation:
            s += f" / {self.operation}"
        if self.unit:
            s += f" on unit {self.unit}"
        s += f" [mode {self.mode}{', INSECURE TEST ANCHOR' if self.insecure_test else ''}]. " + " ".join(self.reasons)
        return s

    def as_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in ("allowed", "gate", "reasons", "mode", "tool", "project_id", "unit",
                                              "operation", "authority", "resource", "estimate", "op_id", "op_key",
                                              "resume", "insecure_test", "details")}


class Refused(Exception):
    def __init__(self, decision: Decision):
        super().__init__(decision.text())
        self.decision = decision


# --------------------------------------------------------------------------- classification

def billing_class(tool: Any) -> str:
    """'paid' | 'free' | 'delegating'. Unset → API/HYBRID count as paid (fail closed)."""
    b = getattr(tool, "billing", "") or ""
    if b in ("paid", "free", "delegating"):
        return b
    rt = getattr(getattr(tool, "runtime", None), "value", getattr(tool, "runtime", ""))
    return "paid" if str(rt) in ("api", "hybrid") else "free"


def operation_for(tool: Any, inputs: dict[str, Any], project: ControlledProject) -> str:
    tools_cfg = project.instrument.get("tools") or {}
    t = tools_cfg.get(getattr(tool, "name", "")) or {}
    if isinstance(t, dict):
        by = t.get("operation_by_input") or {}
        for key, table in by.items():
            v = inputs.get(key)
            if isinstance(table, dict) and isinstance(v, str) and v in table:
                return str(table[v])
        if t.get("operation"):
            return str(t["operation"])
    hint = getattr(tool, "control_operation", None)
    if callable(hint):
        h = hint(inputs)
        if h:
            return str(h)
    cap = str(getattr(tool, "capability", "generic"))
    return DEFAULT_OPERATIONS.get(cap, f"paid.{cap}")


def resolve_unit(inputs: dict[str, Any], ctx: dict[str, Any], project: ControlledProject) -> str:
    if ctx.get("unit"):
        return str(ctx["unit"])
    for rule in project.instrument.get("unit_rules") or []:
        if not isinstance(rule, dict):
            continue
        v = inputs.get(rule.get("input", ""))
        if not isinstance(v, str):
            continue
        m = re.fullmatch(str(rule.get("pattern", "")), v)
        if m:
            out = str(rule.get("unit", "{0}"))
            for i, g in enumerate((m.group(0),) + m.groups()):
                out = out.replace("{" + str(i) + "}", g or "")
            return out
    return ""


# --------------------------------------------------------------------------- input content hashing

def input_files(inputs: dict[str, Any], cwd: Path | None, exclude: set[str]) -> dict[str, str]:
    """{absolute path: sha256} of every local file an operation consumes (excluded keys skipped)."""
    out: dict[str, str] = {}

    def walk(v: Any, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(v, str):
            if v.startswith(("http://", "https://", "data:")) or len(v) > 4096 or "\n" in v:
                return
            if not os.path.isabs(v) and cwd is None:
                return
            p = Path(v) if os.path.isabs(v) else cwd / v
            try:
                if p.is_file():
                    rp = str(p.resolve())
                    out[rp] = sha256_file(Path(rp))
            except (OSError, ValueError):
                return
        elif isinstance(v, dict):
            for k, x in v.items():
                if k not in exclude:
                    walk(x, depth + 1)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x, depth + 1)

    for k, v in inputs.items():
        if k not in exclude:
            walk(v, 1)
    return out


def remote_inputs(inputs: dict[str, Any], exclude: set[str]) -> list[str]:
    out: list[str] = []

    def walk(v: Any, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(v, str):
            if v.startswith(("http://", "https://", "data:", "ftp://", "s3://", "gs://")):
                out.append(v)
        elif isinstance(v, dict):
            for k, x in v.items():
                if k not in exclude:
                    walk(x, depth + 1)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x, depth + 1)

    for k, v in inputs.items():
        if k not in exclude:
            walk(v, 1)
    return out


def canonical_inputs(inputs: dict[str, Any], files: dict[str, str], cwd: Path | None) -> bytes:
    def norm(v: Any) -> Any:
        if isinstance(v, str):
            try:
                p = Path(v) if os.path.isabs(v) else (cwd / v if cwd is not None else None)
                rp = str(p.resolve()) if p is not None and len(v) <= 4096 and "\n" not in v else ""
            except (OSError, ValueError):
                rp = ""
            return {"file_sha256": files[rp]} if rp in files else v
        if isinstance(v, dict):
            return {k: norm(x) for k, x in sorted(v.items()) if k != CONTEXT_KEY}
        if isinstance(v, (list, tuple)):
            return [norm(x) for x in v]
        return v

    return canonical_json(norm(inputs))


# --------------------------------------------------------------------------- authority

@dataclass
class Authority:
    records: list[Record]
    revoked: dict[str, str]
    ignored: list[str]

    def of(self, kind: str) -> list[Record]:
        return [r for r in self.records if r.kind == kind]


def load_authority(project: ControlledProject, store: Store, anchor: Path) -> Authority:
    """Scan the owner store, remember every valid record, and add remembered records whose files are gone."""
    scanned = contract.scan_store(project.owner_store, project.id, anchor)
    valid = [r for r in scanned if r.valid]
    ignored = [f"{r.kind} {r.path.name if r.path else r.id}: {'; '.join(r.problems)}" for r in scanned if not r.valid]
    for r in valid:
        store.remember(project.id, r)
    have = {(r.id, r.sha256) for r in valid}
    for row in store.remembered(project.id):
        if (row["id"], row["sha256"]) in have:
            continue
        rec = contract.verify_bytes(row["kind"], bytes(row["raw"]), bytes(row["sig"]), project.id, anchor)
        if rec.valid:
            valid.append(rec)
            have.add((rec.id, rec.sha256))
    revoked = store.revoked_ids(project.id)
    for r in valid:  # revocations seen in this scan are already in the store; superseded ids as well
        if r.kind == "revocation":
            for rid in r.data.get("revokes", []):
                revoked.setdefault(str(rid), r.id)
    return Authority(valid, revoked, ignored)


def _issued(r: Record) -> _dt.datetime:
    return parse_time(r.issued_at)


def newest(records: list[Record]) -> tuple[Record | None, str]:
    """The newest record by issued_at as a TIME (not a string); two different records with the same instant are
    ambiguous and decide nothing (audit A m-2)."""
    if not records:
        return None, ""
    top = max(records, key=_issued)
    ties = [r for r in records if _issued(r) == _issued(top) and r.id != top.id]
    if ties:
        return None, f"records {top.id} and {ties[0].id} are issued at the same instant; the owner must re-issue one"
    return top, ""


def _record_state(r: Record, auth: Authority, now: _dt.datetime) -> list[str]:
    p = contract.time_problems(r, now)
    if r.id in auth.revoked:
        by = auth.revoked[r.id]
        p.append(f"superseded by {by.split(':', 1)[1]}" if by.startswith("superseded-by:") else f"revoked by {by}")
    return p


def _covers(d: dict[str, Any], unit: str, operation: str) -> bool:
    return (any(glob_match(str(p), unit) for p in d["scope"]["units"]) and operation in d["permitted_operations"])


def config_check(project: ControlledProject, auth: Authority, now: _dt.datetime) -> tuple[bool, str]:
    cands = [r for r in auth.of("approval") if r.data.get("subject", {}).get("kind") == "config"]
    if not cands:
        return False, "no owner approval of kind `config` covers .fcc/bindings.json and .fcc/project.json"
    top, amb = newest(cands)
    if top is None:
        return False, amb
    st = _record_state(top, auth, now)
    if st:
        return False, f"the newest config approval {top.id} is not usable ({'; '.join(st)})"
    want = {a["path"]: a["sha256"] for a in top.data["artifacts"]}
    for f, h in project.config_hashes().items():
        if f not in want:
            return False, f"{top.id} does not cover {f}"
        if h != want[f]:
            return False, f"{f} differs from the version the owner approved in {top.id}"
    return True, top.id


# --------------------------------------------------------------------------- estimates

def _finite(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


def estimate(tool: Any, inputs: dict[str, Any], cost: dict[str, Any] | None) -> tuple[float | None, str]:
    """(estimate, why). The owner-approved binding sets the floor; caller-declared estimates only raise it."""
    if not isinstance(cost, dict) or not cost:
        return None, "the binding gives no cost model for this operation"
    base: float | None = None
    if "fixed" in cost:
        base = _finite(cost["fixed"])
    elif "rate" in cost and "per" in cost:
        basis_fn = getattr(tool, "control_cost_basis", None)
        basis = basis_fn(inputs) if callable(basis_fn) else None
        if isinstance(basis, dict) and cost["per"] in basis:
            raw = basis[cost["per"]]          # the value the tool will actually send (audit A M-4)
        else:
            raw = inputs.get(cost["per"])
            if raw is None:
                args = inputs.get("arguments")
                raw = args.get(cost["per"]) if isinstance(args, dict) else None
        units = _finite(raw if raw is not None else cost.get("default"))
        rate = _finite(cost["rate"])
        base = rate * units if units is not None and rate is not None else None
    elif cost.get("tool_estimate"):
        try:
            base = _finite(tool.estimate_cost(inputs))
        except Exception as exc:  # PriceQuoteRequired and friends
            return None, f"the tool cannot estimate this call ({type(exc).__name__}: {exc})"
        floor = _finite(cost.get("minimum"))
        if base is not None and floor is not None:
            base = max(base, floor)
    if base is None:
        return None, "the cost model did not produce a finite, non-negative estimate"
    for key in cost.get("raise_from", []) or []:
        v = _finite(inputs.get(key))
        if v is not None:
            base = max(base, v)
    if base <= 0 and not ("fixed" in cost and _finite(cost["fixed"]) == 0):
        return None, "a paid operation cannot be reserved at 0 (only a binding with fixed: 0 may cost nothing)"
    return base, "ok"


# --------------------------------------------------------------------------- review (FCC review ledger)

def _review_pass(project: ControlledProject, unit: str, hashes: list[dict[str, Any]]) -> tuple[bool, str]:
    """A captured independent review PASS for the current locked inputs. NOTE: review records are produced inside
    the agent's session and are integrity-chained, not signed; this is a process control (see THREAT_MODEL)."""
    want = {(a["path"], a["sha256"]) for a in hashes}
    path = project.review_ledger
    if not path.is_file():
        return False, f"no review ledger ({path.relative_to(project.root)}); no independent review recorded"
    prev = "0" * 64
    entries = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            return False, f"review ledger line {n} is not JSON"
        body = {k: v for k, v in e.items() if k != "hash"}
        if e.get("prev") != prev or e.get("hash") != sha256_bytes(canonical_json(body)) or e.get("seq") != len(entries) + 1:
            return False, f"review ledger failed its integrity check at line {n}"
        prev = e["hash"]
        entries.append(e)
    for e in reversed(entries):
        if e.get("unit") != unit:
            continue
        rec = project.root / e.get("record", "")
        if not rec.is_file() or sha256_file(rec) != e.get("record_sha256"):
            continue
        got = {(a["path"], a["sha256"]) for a in e.get("artifacts", [])}
        if not want <= got:
            continue
        if e.get("verdict") == "PASS" and int(e.get("blocking", 1)) == 0:
            return True, "review PASS"
        return False, f"the latest independent review for {unit} is {e.get('verdict')} ({e.get('blocking')} blocking)"
    return False, f"no captured independent review PASS for the current locked inputs of {unit}"


# --------------------------------------------------------------------------- main entry points

def _unit_file(unit: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "__", unit)


def resolve_mode(inputs: dict[str, Any], ctx: dict[str, Any], cwd: Path | None) -> tuple[str, MachinePolicy | None,
                                                                                    Path | None, str]:
    """(mode, machine policy, project root, problem). problem != '' means: refuse paid calls."""
    mp = machine_policy()
    try:
        root = attribute_project(inputs, ctx, cwd)
    except ConfigError as e:
        return "controlled/in-process", mp, None, str(e)
    if mp is None and root is None:
        return "standalone", None, None, ""
    if mp is not None and not mp.ok:
        return "controlled/in-process", mp, root, f"machine policy invalid: {mp.problem}"
    mode = "controlled/broker" if (mp is not None and mp.broker_socket) else "controlled/in-process"
    if root is None:
        return mode, mp, None, ("this machine is under a production-control policy: a paid operation must belong "
                                "to a controlled project (name it with inputs['production']['project_root'] or "
                                "OPENMONTAGE_CONTROLLED_PROJECT)")
    return mode, mp, root, ""


def authorize(tool: Any, inputs: dict[str, Any], ctx: dict[str, Any] | None = None, cwd: Path | None = None,
              now: _dt.datetime | None = None, store: Store | None = None, forced_mode: str | None = None,
              project_root: Path | None = None, file_hashes: dict[str, str] | None = None) -> Decision:
    """Decide a paid call and reserve its estimate. Never raises for policy reasons: returns a refusal."""
    ctx = dict(ctx or {})
    if cwd is None:
        try:
            cwd = Path.cwd()
        except OSError:          # the process's working directory was deleted: attribute from absolute paths only
            cwd = None
    now = now or now_utc()
    d = Decision(False, tool=getattr(tool, "name", type(tool).__name__))
    if project_root is not None:
        mode, mp, root, problem = forced_mode or "controlled/broker", None, project_root, ""
    else:
        mode, mp, root, problem = resolve_mode(inputs, ctx, cwd)
    d.mode = mode
    if mode == "standalone":
        d.allowed, d.gate = True, "STANDALONE"
        d.reasons.append("no controlled project and no machine policy: standalone OpenMontage behaviour")
        return d
    if problem:
        d.gate = "G-MODE"
        d.reasons.append(problem)
        return d
    assert root is not None
    try:
        project = load_project(root)
    except ConfigError as e:
        d.gate = "G-CONFIG"
        d.reasons.append(str(e))
        return d
    d.project_id, d.project_root = project.id, str(project.root)
    if mode == "controlled/broker" and forced_mode is None:
        d.allowed, d.gate = True, "FORWARD"
        d.reasons.append(f"forwarded to the broker at {mp.broker_socket if mp else '?'}")
        d.details["broker_socket"] = mp.broker_socket if mp else None
        return d

    anchor, apol, insecure = resolve_anchor(mp) if forced_mode is None else (ctx["_anchor"], ctx["_anchor_policy"], False)
    d.insecure_test = insecure
    a = contract.check_anchor(anchor, apol)
    if not a.ok:
        d.gate = "G-ANCHOR"
        d.reasons.append(f"trust anchor rejected: {a.reason}")
        return d
    own_store = store is None
    try:
        store = store or Store(project.control_db)
    except StoreError as e:
        d.gate = "G-STORE"
        d.reasons.append(str(e))
        return d
    d.store_path = str(store.path)
    try:
        return _authorize(tool, inputs, ctx, cwd, now, project, store, anchor, d, file_hashes)
    except StoreError as e:
        d.allowed = False
        d.gate = "G-STORE"
        d.reasons.append(str(e))
        return d
    finally:
        if own_store:
            store.close()


def _authorize(tool: Any, inputs: dict[str, Any], ctx: dict[str, Any], cwd: Path, now: _dt.datetime,
               project: ControlledProject, store: Store, anchor: Path, d: Decision,
               file_hashes: dict[str, str] | None = None) -> Decision:
    try:
        auth = load_authority(project, store, anchor)
    except (OSError, RuntimeError) as e:
        d.gate = "G-AUTH"
        d.reasons.append(f"owner records could not be verified: {e}")
        return d
    if auth.ignored:
        d.details["ignored_records"] = auth.ignored[:10]

    ok, why = config_check(project, auth, now)
    if not ok:
        d.gate = "G-CONFIG"
        d.reasons.append(f"paid operations need owner-approved configuration: {why}")
        return d
    d.details["config_approval"] = why

    unit = resolve_unit(inputs, ctx, project)
    d.unit = unit
    if not unit:
        d.gate = "G-UNIT"
        d.reasons.append("the production unit could not be determined (pass inputs['production']['unit'] or add an "
                         "instrument unit_rule for this tool); an unattributed paid call is refused")
        return d
    operation = operation_for(tool, inputs, project)
    d.operation = operation
    cap = project.capability(operation)
    if cap is None:
        d.gate = "G-BINDING"
        d.reasons.append(f"operation {operation} has no binding in .fcc/bindings.json")
        return d
    if cap.get("cost_class") != "paid":
        d.gate = "G-BINDING"
        d.reasons.append(f"binding {operation} is not marked paid but {d.tool} is a billed tool")
        return d
    requires = set(cap.get("requires", DEFAULT_REQUIRES))

    # --- authority: the newest covering record decides; no fallback to older ones
    dels = [r for r in auth.of("delegation") if _covers(r.data, unit, operation)]
    apps = [r for r in auth.of("approval") if approval_covers(r.data, unit)
            and operation in r.data.get("authorizes", [])]
    pool = dels or apps
    if not pool:
        d.gate = "G-AUTH"
        d.reasons.append(f"no owner authorization covers {operation} on {unit}")
        if auth.ignored:
            d.reasons.append("ignored records: " + " | ".join(auth.ignored[:4]))
        return d
    authority, amb = newest(pool)
    if authority is None:
        d.gate = "G-AUTH"
        d.reasons.append(amb)
        return d
    if ctx.get("authority") and ctx["authority"] != authority.id:
        # the caller may assert which authority it expects, never choose an older one (audit A M-1)
        d.gate = "G-AUTH"
        d.reasons.append(f"the call names authority {ctx['authority']} but the newest covering authority is "
                         f"{authority.id}; older authority is superseded and is not used")
        return d
    st = _record_state(authority, auth, now)
    if st:
        d.gate = "G-AUTH"
        d.reasons.append(f"the newest authority covering {unit}/{operation} is {authority.id}: "
                         f"{'; '.join(st)}. Older authority is superseded and is not used.")
        return d
    d.authority = authority.id
    A = authority.data
    if authority.remembered:
        d.details["authority_remembered"] = True

    # --- locks and content hashes
    exclude = DEFAULT_INPUT_EXCLUDE | set(project.instrument.get("input_exclude") or [])
    files = file_hashes if file_hashes is not None else input_files(inputs, cwd, exclude)
    root_s = str(project.root.resolve())
    outside = [p for p in files if not (p == root_s or p.startswith(root_s + os.sep))]
    if outside:
        # never read, hash or send files from outside the project (and never echo their hashes: audit A M-2)
        d.gate = "G-INPUT"
        d.reasons.append(f"{len(outside)} input file(s) lie outside the controlled project; paid operations may "
                         "consume only project files")
        return d
    d.details["inputs"] = {os.path.relpath(p, root_s): h for p, h in files.items()}
    remote = remote_inputs(inputs, exclude)
    locked: list[dict[str, Any]] = []
    identities: list[str] | None = None
    if "reference_lock" in requires:
        lock_mode = A.get("reference_lock", "owner") if authority.kind == "delegation" else "owner"
        if lock_mode == "owner":
            # single-unit approvals of the unit and multi-unit approvals listing it (FCC ADR-0031); newest wins
            cands = [r for r in auth.of("approval") if approval_covers(r.data, unit)
                     and r.data["subject"]["kind"] in ("reference_frame", "inputs")]
            if not cands:
                d.gate = "G-LOCK"
                d.reasons.append(f"no signed owner approval of the inputs of {unit}")
                return d
            appr, amb = newest(cands)
            if appr is None:
                d.gate = "G-LOCK"
                d.reasons.append(amb)
                return d
            st = _record_state(appr, auth, now)
            if st:
                d.gate = "G-LOCK"
                d.reasons.append(f"the newest input approval {appr.id} is not usable ({'; '.join(st)})")
                return d
            # only this unit's files of a multi-unit approval; identities are record-wide
            locked, identities = approval_artifacts(appr.data, unit), appr.data.get("identities")
            d.details["lock"] = appr.id
        else:
            lf = project.locks_dir / f"{_unit_file(unit)}.json"
            try:
                lock = json.loads(lf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                d.gate = "G-LOCK"
                d.reasons.append(f"no input lock record for {unit}")
                return d
            if lock.get("schema") != "fcc.lock@1" or lock.get("unit") != unit or not lock.get("artifacts"):
                d.gate = "G-LOCK"
                d.reasons.append(f"lock record {lf.name} is malformed or for another unit")
                return d
            locked, identities = lock["artifacts"], lock.get("identities")
            d.details["lock"] = str(lf.relative_to(project.root))
        if remote:
            # a URL or data: input bypasses content verification (audit A M-3): not allowed under a lock
            d.gate = "G-LOCK"
            d.reasons.append(f"remote/inline inputs ({', '.join(x[:60] for x in remote[:3])}) cannot be verified "
                             "against the lock; stage the locked file locally instead")
            return d
        lockmap: dict[str, str] = {}
        bad: list[str] = []
        for art in locked:
            p = Path(art["path"])
            if p.is_absolute() or ".." in p.parts:
                d.gate = "G-LOCK"
                d.reasons.append(f"lock artifact {art['path']} is not a project-relative path")
                return d
            p = project.root / p
            rp = str(p.resolve())
            lockmap[rp] = art["sha256"]
            if not p.is_file():
                bad.append(f"{art['path']} is missing")
            elif sha256_file(p) != art["sha256"]:
                bad.append(f"{art['path']} changed after it was locked/approved")
        unlocked = [os.path.relpath(p, project.root) for p, h in files.items() if lockmap.get(p) != h]
        if bad or unlocked:
            d.gate = "G-LOCK"
            if bad:
                d.reasons.append("locked inputs are stale: " + "; ".join(bad) + ".")
            if unlocked:
                d.reasons.append("inputs not covered by the lock with these exact bytes: " + ", ".join(unlocked) + ".")
            return d

    if authority.kind == "delegation" and A.get("require_review"):
        ok, why = _review_pass(project, unit, locked)
        if not ok:
            d.gate = "G-REVIEW"
            d.reasons.append(why)
            return d

    if "consent" in requires and (project.data.get("consent") or {}).get("required", False):
        if identities is None:
            d.gate = "G-CONSENT"
            d.reasons.append("the governing lock/approval does not declare `identities` ([] when none)")
            return d
        consents = [r for r in auth.of("consent") if not _record_state(r, auth, now)]
        for ident in identities:
            if not any(c.data["identity"] == ident and operation in c.data["uses"] for c in consents):
                d.gate = "G-CONSENT"
                d.reasons.append(f"no valid consent covers identity {ident} for {operation}")
                return d

    # --- estimate and resource
    cost = cap.get("cost")
    est, why = estimate(tool, inputs, cost)
    if est is None:
        d.gate = "G-BUDGET"
        d.reasons.append(f"no usable estimate: {why}")
        return d
    budgets = budgets_of(A) if authority.kind == "delegation" else (
        [{"unit": A["budget"]["unit"], "limit": float(A["budget"]["limit"]), "operations": None}]
        if isinstance(A.get("budget"), dict) else [])
    resource = (cost or {}).get("resource") or (budgets[0]["unit"] if len(budgets) == 1 else "")
    applicable = [b for b in budgets if b["unit"] == resource and (b["operations"] is None or operation in b["operations"])]
    if "budget" in requires and not applicable:
        d.gate = "G-BUDGET"
        d.reasons.append(f"authority {authority.id} defines no {resource or '(unnamed)'} budget for {operation}")
        return d
    d.resource, d.estimate = resource, est

    attempt = int(ctx.get("attempt") or inputs.get("attempt") or 1)
    files_canon = canonical_inputs(inputs, files, cwd)
    op_key = sha256_bytes(canonical_json({"tool": d.tool, "unit": unit, "operation": operation, "attempt": attempt,
                                          "inputs": files_canon.decode("utf-8")}))
    d.op_key = op_key
    retry_limit = int(A.get("retry_limit", 1))
    if isinstance(cap.get("retry_limit"), int) and cap["retry_limit"] >= 1:
        retry_limit = min(retry_limit, cap["retry_limit"])
    resumable = bool(getattr(tool, "control_resume_supported", False))

    with store.tx() as c:
        prev = store.by_key(c, project.id, op_key)
        if prev is not None:
            state = prev["state"]
            # evidence comes ONLY from the instrument's own store (provider job id noted at submit time), never from a
            # tool ledger the caller can write (audit A C-1, PoC5c)
            job = (json.loads(prev["detail"] or "{}") or {}).get("provider_job")
            if state == "released":
                pass  # nothing was submitted before: a fresh reservation follows (it counts again)
            elif state in ("failed", "unknown", "reserved") and resumable and job:
                d.allowed, d.gate, d.resume, d.op_id = True, "RESUME", True, prev["op_id"]
                d.details["provider_job"] = job
                d.reasons.append(f"operation {prev['op_id']} ({state}) was submitted as provider job {job}: resuming "
                                 "(poll/download only; a new submission is refused)")
                return d
            else:
                d.gate = "G-DUPLICATE"
                d.reasons.append(
                    f"this exact operation was already {state} as {prev['op_id']}. "
                    + ("Its submission status is unknown: it is never retried automatically; reconcile it "
                       "(`python -m lib.production_control reconcile`) and use a new attempt number."
                       if state in ("unknown", "reserved") else
                       "It is already completed: reuse its result (see `status`); buying the same unit again needs a "
                       "recorded reason (a changed upstream input or an owner decision) and a new attempt number."
                       if state == "completed" else
                       "Diagnose the failure (failure class, origin) before a new attempt number."
                       if state == "failed" else ""))
                d.op_id = prev["op_id"]
                return d
        if "retry_limit" in requires:
            used = store.attempts(c, project.id, authority.id, unit, operation)
            if used >= retry_limit:
                d.gate = "G-RETRY"
                d.reasons.append(f"attempt limit reached: {used} of {retry_limit} paid attempts used for {unit} / "
                                 f"{operation} under {authority.id}")
                return d
            d.details["attempt_number"] = used + 1
        if "budget" in requires:
            for b in applicable:
                spent = store.consumed(c, project.id, authority.id, resource, b["operations"])
                if spent + est > b["limit"] + 1e-9:
                    d.gate = "G-BUDGET"
                    d.reasons.append(f"budget exhausted: consumed {spent:g} + estimate {est:g} > limit {b['limit']:g} "
                                     f"{resource} under {authority.id}")
                    return d
                d.details["budget"] = {"consumed_before": spent, "estimate": est, "limit": b["limit"],
                                       "resource": resource}
        if prev is not None and prev["state"] == "released":
            c.execute("DELETE FROM reservations WHERE op_id=?", (prev["op_id"],))
            store.event(c, project.id, prev["op_id"], "re-reserve-after-release", {})
        d.op_id = store.insert(c, project_id=project.id, op_key=op_key, authority=authority.id, unit=unit,
                               operation=operation, tool=d.tool, resource=resource, estimate=est, attempt=attempt,
                               detail={"inputs": d.details.get("inputs"), "lock": d.details.get("lock"),
                                       "stage": ctx.get("stage"), "skill": ctx.get("skill"),
                                       "mode": d.mode, "insecure_test": d.insecure_test})
    d.allowed, d.gate = True, "ALL"
    d.reasons.append(f"authority {authority.id}; inputs locked; reserved {est:g} {resource} as {d.op_id}")
    return d


def settle(d: Decision, result: Any = None, exc: BaseException | None = None, tool: Any = None,
           store: Store | None = None) -> None:
    """Record the outcome of an allowed, reserved operation. Never raises."""
    if not d.allowed or not d.op_id or d.gate not in ("ALL", "RESUME"):
        return
    own = store is None
    try:
        store = store or Store(Path(d.store_path))
    except StoreError:
        return
    try:
        row = store.get(d.op_id)
        if row is None:
            return
        actual, actual_basis = None, None
        noted = (json.loads(row["detail"] or "{}") or {}).get("provider_credits")
        if isinstance(noted, (int, float)):
            actual = float(noted)       # reported by the provider at submission, recorded by the instrument
            actual_basis = "provider"
        elif result is not None and tool is not None and callable(getattr(tool, "control_actual_charge", None)):
            try:
                actual = tool.control_actual_charge(result, d.resource)
            except Exception:
                actual = None
            if actual is not None:
                try:   # 'provider' (reported) or 'price-table' (the tool's verified price; the provider gave none)
                    basis_fn = getattr(tool, "control_actual_basis", None)
                    actual_basis = (basis_fn(result, d.resource) if callable(basis_fn) else None) or "provider"
                except Exception:
                    actual_basis = "provider"
        data = getattr(result, "data", None) or {}
        if exc is not None:
            state, detail = "unknown", {"error": f"{type(exc).__name__}: {exc}"[:500]}
        elif getattr(result, "success", False):
            state, detail = "completed", {"artifacts": list(getattr(result, "artifacts", []) or [])[:20]}
        elif isinstance(data, dict) and data.get("provider_submitted") is False \
                and not (json.loads(row["detail"] or "{}") or {}).get("provider_job"):
            state, detail = "released", {"error": str(getattr(result, "error", ""))[:500],
                                         "reason": "the tool reported that nothing was submitted"}
        else:
            state, detail = "failed", {"error": str(getattr(result, "error", ""))[:500]}
        if actual is not None and actual_basis:
            detail["actual_basis"] = str(actual_basis)
        if d.resume and row["state"] == "completed":
            store.log(row["project_id"], "resume-noop", {"result": state}, d.op_id)
            return
        if d.resume and state == "released":
            state = row["state"] if row["state"] != "reserved" else "unknown"
        try:
            new = store.settle(d.op_id, state, actual, detail)
        except StoreError:
            return
        _emit_analytics(d, new, detail, tool)
    finally:
        if own:
            store.close()


ANALYTICS_OP_TYPES = {"generation.video.submit": "video", "generation.image.submit": "frame_image",
                      "generation.audio.voice": "speech", "generation.audio.sfx": "music_sfx",
                      "generation.audio.music": "music_sfx", "generation.lipsync": "lipsync",
                      "enhance.paid": "upscale"}
ANALYTICS_STATUS = {"completed": "COMPLETED", "failed": "FAILED", "released": "CANCELLED", "unknown": "RUNNING",
                    "reserved": "RUNNING"}


def analytics_record(d: Decision, row: Any, detail: dict[str, Any], rules: dict[str, Any] | None) -> dict[str, Any]:
    """An ops.jsonl record that `lib/prod_analytics` sync accepts (op_type/status/category CHECK lists). One natural
    key per operation (`op:control-<op_id>`), so a later settle updates the same attempt row."""
    resource = row["resource"] if row["resource"] in ("kling_credits", "usd", "elevenlabs_chars") else None
    charges = ([{"resource": resource, "amount": row["consumed"],
                 "basis": "actual" if row["actual"] is not None and row["state"] == "completed" else "estimated",
                 "note": f"production control {row['op_id']} ({row['state']})"}] if resource else [])
    unit, clip = None, None
    r = rules or {}
    m = re.fullmatch(str(r.get("pattern", "")), d.unit or "") if r.get("pattern") else None
    if m:
        groups = (m.group(0),) + m.groups()
        fill = lambda t: re.sub(r"\{(\d+)\}", lambda x: groups[int(x.group(1))] or "", str(t))  # noqa: E731
        unit, clip = fill(r.get("unit", "{0}")), (fill(r["clip"]) if r.get("clip") else None)
    op = {"key": f"control-{row['op_id']}", "op_type": ANALYTICS_OP_TYPES.get(d.operation, "other"),
          "provider": d.tool, "category": "external_wait", "status": ANALYTICS_STATUS.get(row["state"], "FAILED"),
          "failure_kind": "technical" if row["state"] == "failed" else None, "unit": unit, "clip": clip,
          "attempt_no": row["attempt"], "charges": charges, "error": detail.get("error"),
          "note": f"production control: {d.operation} on {d.unit} under {d.authority} ({row['state']})",
          "fcc": {"unit": d.unit, "operation": d.operation, "authority": d.authority, "op_id": row["op_id"],
                  "state": row["state"], "project_id": d.project_id}}
    return {k: v for k, v in op.items() if v is not None}


def _emit_analytics(d: Decision, row: Any, detail: dict[str, Any], tool: Any = None) -> None:
    """Measurement only (ADR-0023): the analytics layer is fed, never consulted for authorization. Tools whose own
    provider ledger is already collected by prod_analytics (`control_analytics = False`, e.g. Kling's jobs ledger)
    are not emitted again (no double counting)."""
    if tool is not None and getattr(tool, "control_analytics", True) is False:
        return
    try:
        from lib.prod_analytics import record as _rec
    except Exception:
        return
    target = _analytics_target(d)
    if target is None:
        return
    rules = None
    try:
        b = json.loads((Path(d.project_root) / ".fcc/bindings.json").read_text(encoding="utf-8"))
        rules = ((b.get("instrument") or {}).get("analytics") or None)
    except (OSError, ValueError):
        pass
    op = analytics_record(d, row, detail, rules)
    if target == "record_op":
        _rec.record_op(**op)
        return
    try:
        import fcntl
        op.setdefault("recorded_at", contract.iso(now_utc()))
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(json.dumps(op, default=str, ensure_ascii=False) + "\n")
            fcntl.flock(fh, fcntl.LOCK_UN)
    except Exception:
        return


def _analytics_target(d: Decision) -> Any:
    """Where the measurement record goes: the explicit OM_ANALYTICS_OPS log; the active analytics series when it
    IS this controlled project; the project's declared `analytics.ops_log`; otherwise nowhere (never into another
    film's analytics)."""
    try:
        from lib.prod_analytics.series_root import getenv
        if getenv("OM_ANALYTICS_OPS", "LEGACY_ANALYTICS_OPS"):
            return "record_op"
    except Exception:
        if os.environ.get("OM_ANALYTICS_OPS") or os.environ.get("LEGACY_ANALYTICS_OPS"):
            return "record_op"
    root = Path(d.project_root) if d.project_root else None
    if root is None:
        return None
    try:
        from lib.prod_analytics import series_root
        active = series_root.require()
        if Path(active.series_dir).resolve() == root.resolve():
            return "record_op"
    except Exception:
        pass
    try:
        cfg = json.loads((root / ".fcc/project.json").read_text(encoding="utf-8")).get("analytics") or {}
        if isinstance(cfg, dict) and isinstance(cfg.get("ops_log"), str):
            return root / cfg["ops_log"]
    except (OSError, ValueError):
        pass
    return None
