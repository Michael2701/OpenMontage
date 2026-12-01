"""Owner authority records: verification of the published FilmCrewCodex record contract (ADR-0018).

A record is a JSON file plus a detached OpenSSH signature ``<file>.sig`` made with ``ssh-keygen -Y sign`` under a
per-kind namespace. OpenMontage verifies records itself; it never imports FilmCrewCodex. Contract:

    fcc.approval@1    {id, project_id, principal, issued_at, subject{unit, kind} | subject{units[], kind},
                       artifacts[{path, sha256, unit?}], statement, expires_at?, authorizes?[], identities?[],
                       releases?[]}
                      multi-unit form (FCC ADR-0031): every artifact carries a unit of subject.units, every listed
                      unit has an artifact; a unit is locked with only the artifacts tagged with it
    fcc.delegation@1  {id, project_id, principal, issued_at, expires_at, scope{units[]}, permitted_operations[],
                       budget{unit, limit} | budgets[{unit, limit, operations?[]}], retry_limit, reference_lock,
                       reserved_decisions, statement, require_review?, supersedes?[]}
    fcc.revocation@1  {id, project_id, principal, issued_at, revokes[], statement}
    fcc.consent@1     {id, project_id, principal, issued_at, identity, uses[], statement, expires_at?}

The trust anchor is an OpenSSH ``allowed_signers`` file. In ``strict`` policy it must not be modifiable by the
current user (file or any parent directory), so a process running as the agent's user cannot swap it.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NAMESPACES = {
    "approval": "filmcrewcodex-approval",
    "delegation": "filmcrewcodex-delegation",
    "revocation": "filmcrewcodex-revocation",
    "consent": "filmcrewcodex-consent",
}
KINDS = tuple(NAMESPACES)
DIRS = {"approval": "approvals", "delegation": "delegations", "revocation": "revocations", "consent": "consent"}
STRICT_ANCHOR = Path("/etc/filmcrewcodex/allowed_signers")

_REQUIRED = {
    "approval": {"id", "project_id", "principal", "issued_at", "subject", "artifacts", "statement"},
    "delegation": {"id", "project_id", "principal", "issued_at", "expires_at", "scope", "permitted_operations",
                   "retry_limit", "reference_lock", "reserved_decisions", "statement"},
    "revocation": {"id", "project_id", "principal", "issued_at", "revokes", "statement"},
    "consent": {"id", "project_id", "principal", "issued_at", "identity", "uses", "statement"},
}


# --------------------------------------------------------------------------- small helpers

def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def now_utc() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def iso(t: _dt.datetime) -> str:
    return t.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: str) -> _dt.datetime:
    v = str(value).strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    t = _dt.datetime.fromisoformat(v)
    return t if t.tzinfo else t.replace(tzinfo=_dt.timezone.utc)


def glob_match(pattern: str, value: str) -> bool:
    """fnmatch-style match where '*' does not cross '/', '**' does (same semantics as FilmCrewCodex)."""
    import re

    i, out = 0, ""
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**", i):
            out += ".*"
            i += 2
            if i < len(pattern) and pattern[i] == "/":
                i += 1
                out = out[:-2] + "(?:.*/)?"
            continue
        out += "[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c)
        i += 1
    return re.fullmatch(out, value) is not None


# --------------------------------------------------------------------------- trust anchor and signatures

@dataclass
class AnchorStatus:
    path: Path
    policy: str
    ok: bool
    reason: str


def _ssh_keygen() -> str:
    exe = shutil.which("ssh-keygen") or ("/usr/bin/ssh-keygen" if Path("/usr/bin/ssh-keygen").is_file() else None)
    if not exe:
        raise RuntimeError("ssh-keygen not found; OpenSSH >= 8.2 is required to verify owner signatures")
    return exe


def user_can_modify(p: Path, uid: int | None = None, groups: list[int] | None = None) -> bool:
    st = p.stat()
    uid = os.getuid() if uid is None else uid
    groups = os.getgroups() if groups is None else groups
    if st.st_uid == uid:
        return True
    if st.st_mode & stat.S_IWOTH:
        return True
    return bool(st.st_mode & stat.S_IWGRP and st.st_gid in groups)


def check_anchor(path: Path, policy: str) -> AnchorStatus:
    if policy not in ("strict", "user"):
        return AnchorStatus(path, policy, False, f"unknown anchor policy {policy!r}")
    if path.is_symlink():
        return AnchorStatus(path, policy, False, f"trust anchor {path} is a symlink")
    if not path.is_file():
        return AnchorStatus(path, policy, False, f"trust anchor {path} not found")
    if policy == "user":
        return AnchorStatus(path, policy, True, "user-writable anchor accepted (test policy; not tamper-proof)")
    if os.getuid() == 0:
        return AnchorStatus(path, policy, False, "strict policy cannot be verified when running as root")
    for p in [path] + list(path.resolve().parents):
        try:
            if user_can_modify(p):
                return AnchorStatus(path, policy, False, f"{p} is modifiable by the current user; strict policy "
                                                         "requires a root-owned, non-writable trust anchor")
        except FileNotFoundError:
            return AnchorStatus(path, policy, False, f"{p} missing")
    return AnchorStatus(path, policy, True, "strict anchor")


def verify_signature(payload: bytes, sig: Path, principal: str, kind: str, anchor: Path) -> tuple[bool, str]:
    if not sig.is_file():
        return False, f"no signature file {sig.name}"
    ns = NAMESPACES.get(kind)
    if ns is None:
        return False, f"unknown record kind {kind!r}"
    if not principal or any(c in principal for c in " \t\n,*?!\"'"):
        return False, f"invalid principal {principal!r}"
    r = subprocess.run([_ssh_keygen(), "-Y", "verify", "-f", str(anchor), "-I", principal, "-n", ns, "-s", str(sig)],
                       input=payload, capture_output=True)
    if r.returncode == 0:
        return True, "signature valid"
    msg = (r.stderr or r.stdout).decode("utf-8", "replace").strip()
    return False, msg.splitlines()[-1] if msg else "invalid signature"


def sign_file(path: Path, private_key: Path, kind: str) -> Path:
    """Test helper and owner tooling only: create ``<path>.sig`` (never through an ssh-agent)."""
    env = dict(os.environ)
    env.pop("SSH_AUTH_SOCK", None)
    sig = Path(str(path) + ".sig")
    if sig.exists():
        sig.unlink()
    r = subprocess.run([_ssh_keygen(), "-Y", "sign", "-f", str(private_key), "-n", NAMESPACES[kind], str(path)],
                       env=env, capture_output=True, text=True)
    if r.returncode != 0 or not sig.exists():
        raise RuntimeError(f"signing failed: {r.stderr.strip()}")
    return sig


# --------------------------------------------------------------------------- records

@dataclass
class Record:
    kind: str
    path: Path | None
    data: dict[str, Any]
    raw: bytes = b""
    sig: bytes = b""
    valid: bool = False
    problems: list[str] = field(default_factory=list)
    remembered: bool = False  # known from the control registry; the file is gone or changed

    @property
    def id(self) -> str:
        return str(self.data.get("id", self.path.stem if self.path else ""))

    @property
    def sha256(self) -> str:
        return sha256_bytes(self.raw)

    @property
    def issued_at(self) -> str:
        return str(self.data.get("issued_at", ""))


def validate_structure(kind: str, data: Any) -> list[str]:
    p: list[str] = []
    if not isinstance(data, dict):
        return ["record is not a JSON object"]
    if data.get("type") != kind:
        p.append(f"type must be {kind!r}")
    if data.get("schema") != f"fcc.{kind}@1":
        p.append(f"schema must be 'fcc.{kind}@1'")
    missing = _REQUIRED[kind] - set(data)
    if missing:
        p.append("missing fields: " + ", ".join(sorted(missing)))
    for tf in ("issued_at", "expires_at"):
        if data.get(tf) is not None:
            try:
                parse_time(str(data[tf]))
            except ValueError:
                p.append(f"{tf} is not an ISO-8601 time")
    if not isinstance(data.get("id"), str) or not data.get("id") or "/" in str(data.get("id")):
        p.append("id must be a non-empty string without '/'")
    if kind == "approval":
        arts = data.get("artifacts")
        if not isinstance(arts, list) or not arts:
            p.append("artifacts must be a non-empty list of {path, sha256}")
            arts = []
        else:
            for a in arts:
                if not (isinstance(a, dict) and isinstance(a.get("path"), str) and isinstance(a.get("sha256"), str)
                        and len(a["sha256"]) == 64):
                    p.append(f"bad artifact entry {a!r}")
        subj = data.get("subject")
        if not (isinstance(subj, dict) and isinstance(subj.get("kind"), str)):
            p.append("subject must be {unit, kind} or {units, kind}")
        elif "units" in subj:
            p += _multi_unit_problems(subj, arts)
        elif not isinstance(subj.get("unit"), str):
            p.append("subject must be {unit, kind} or {units, kind}")
        for lf in ("identities", "authorizes", "releases"):
            if lf in data and not isinstance(data[lf], list):
                p.append(f"{lf} must be a list")
    if kind == "delegation":
        sc = data.get("scope")
        if not (isinstance(sc, dict) and isinstance(sc.get("units"), list) and sc["units"]):
            p.append("scope.units must be a non-empty list of unit patterns")
        if not budgets_of(data):
            p.append("budget must be {unit, limit>=0} or budgets a non-empty list of them")
        if not (isinstance(data.get("retry_limit"), int) and not isinstance(data.get("retry_limit"), bool)
                and data["retry_limit"] >= 1):
            p.append("retry_limit must be an integer >= 1")
        if data.get("reference_lock") not in ("owner", "delegated"):
            p.append("reference_lock must be 'owner' or 'delegated'")
        if not isinstance(data.get("permitted_operations"), list):
            p.append("permitted_operations must be a list")
        if "supersedes" in data and not isinstance(data["supersedes"], list):
            p.append("supersedes must be a list of record ids")
    if kind == "revocation" and not (isinstance(data.get("revokes"), list) and data["revokes"]):
        p.append("revokes must be a non-empty list of record ids")
    if kind == "consent" and not isinstance(data.get("uses"), list):
        p.append("uses must be a list of capability names")
    return p


def _multi_unit_problems(subj: dict[str, Any], arts: list[Any]) -> list[str]:
    units = subj.get("units")
    if not (isinstance(units, list) and units and all(isinstance(u, str) and u for u in units)):
        return ["subject.units must be a non-empty list of unit names"]
    p: list[str] = []
    if len(set(units)) != len(units):
        p.append("subject.units lists a unit twice")
    if "unit" in subj:
        # mutually exclusive: an older gate reads subject.unit and would lock that unit with every artifact
        p.append("subject.unit and subject.units are mutually exclusive")
    globbed = [u for u in units if any(c in u for c in "*?[")]
    if globbed:
        p.append("subject.units must name exact units, not patterns: " + ", ".join(globbed))
    tagged: set[str] = set()
    for a in arts:
        u = a.get("unit") if isinstance(a, dict) else None
        if u not in units:
            p.append(f"artifact {a.get('path') if isinstance(a, dict) else a!r} of a multi-unit approval must carry "
                     "a unit from subject.units")
        else:
            tagged.add(u)
    missing = [u for u in units if u not in tagged]
    if missing:
        p.append("units without an artifact: " + ", ".join(missing))
    return p


def approval_covers(data: dict[str, Any], unit: str) -> bool:
    """subject.unit is the unit, or subject.units (multi-unit form) contains it."""
    s = data.get("subject") or {}
    if isinstance(s.get("units"), list):
        return unit in s["units"]
    return s.get("unit") == unit


def approval_artifacts(data: dict[str, Any], unit: str) -> list[dict[str, Any]]:
    """The artifacts an approval locks for ``unit``: only those tagged with it (multi-unit form), else all."""
    if not approval_covers(data, unit):
        return []
    arts = data.get("artifacts") or []
    if isinstance((data.get("subject") or {}).get("units"), list):
        return [a for a in arts if a.get("unit") == unit]
    return list(arts)


def budgets_of(delegation: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalized budgets: [{unit, limit, operations|None}]; [] if malformed (→ invalid record)."""
    raw: list[Any] = []
    if "budgets" in delegation:
        raw = delegation["budgets"] if isinstance(delegation["budgets"], list) else []
        if not raw:
            return []
    elif "budget" in delegation:
        raw = [delegation["budget"]]
    else:
        return []
    out = []
    for b in raw:
        lim = b.get("limit") if isinstance(b, dict) else None
        if not (isinstance(b, dict) and isinstance(b.get("unit"), str) and b["unit"]
                and isinstance(lim, (int, float)) and not isinstance(lim, bool) and lim >= 0 and lim == lim
                and lim != float("inf")):
            return []
        ops = b.get("operations")
        if ops is not None and not (isinstance(ops, list) and all(isinstance(x, str) for x in ops)):
            return []
        out.append({"unit": b["unit"], "limit": float(lim), "operations": ops})
    return out


def load_record(kind: str, f: Path, project_id: str, anchor: Path) -> Record:
    try:
        raw = f.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as e:
        return Record(kind, f, {}, b"", b"", False, [f"unreadable: {e}"])
    sigp = Path(str(f) + ".sig")
    try:
        sigb = sigp.read_bytes()
    except OSError:
        sigb = b""
    rec = Record(kind, f, data if isinstance(data, dict) else {}, raw, sigb)
    rec.problems = validate_structure(kind, data)
    if not rec.problems:
        ok, why = verify_signature(raw, sigp, str(data.get("principal")), kind, anchor)
        if not ok:
            rec.problems.append(f"signature: {why}")
    if not rec.problems and data.get("project_id") != project_id:
        rec.problems.append(f"project_id {data.get('project_id')!r} is not this project ({project_id!r})")
    rec.valid = not rec.problems
    return rec


def verify_bytes(kind: str, raw: bytes, sig: bytes, project_id: str, anchor: Path) -> Record:
    """Re-verify a remembered record from its stored bytes (the file on disk may be gone)."""
    import tempfile

    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        return Record(kind, None, {}, raw, sig, False, [f"unreadable: {e}"], remembered=True)
    rec = Record(kind, None, data if isinstance(data, dict) else {}, raw, sig, remembered=True)
    rec.problems = validate_structure(kind, data)
    if not rec.problems:
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "r.sig"
            sp.write_bytes(sig)
            ok, why = verify_signature(raw, sp, str(data.get("principal")), kind, anchor)
        if not ok:
            rec.problems.append(f"signature: {why}")
    if not rec.problems and data.get("project_id") != project_id:
        rec.problems.append("project_id mismatch")
    rec.valid = not rec.problems
    return rec


def time_problems(rec: Record, now: _dt.datetime) -> list[str]:
    p = []
    if parse_time(rec.data["issued_at"]) > now:
        p.append("issued in the future")
    exp = rec.data.get("expires_at")
    if exp and parse_time(exp) <= now:
        p.append(f"expired at {exp}")
    return p


def scan_store(store: Path, project_id: str, anchor: Path) -> list[Record]:
    out: list[Record] = []
    for kind in KINDS:
        d = store / DIRS[kind]
        if d.is_dir() and not d.is_symlink():
            for f in sorted(d.glob("*.json")):
                if f.is_file() and not f.is_symlink():
                    out.append(load_record(kind, f, project_id, anchor))
    return out
