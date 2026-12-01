"""Budgets and spend from production control: the ``control`` collector.

Budgets come ONLY from owner-signed delegations (``<project>/.fcc/owner/delegations``, verified like production
control verifies them: signature against the trust anchor, project id, expiry, revocation); spend comes from the
production-control store (``<project>/.fcc/instrument/control.db`` table ``reservations``), opened read-only. Both are
copied into ``delegation_budget`` / ``control_reservation`` so reports and budget checks read one place.

A project without ``.fcc`` has no delegations and therefore no budgets (its spend is still counted from the other
sources). This module never writes to the project and is never an authorization mechanism: production control stays
the authority; analytics only reports.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import db, series_root


class ControlStoreError(RuntimeError):
    """The control store exists but cannot be read: delegations cannot be checked for revocation."""


def project_root() -> Path | None:
    try:
        root = series_root.require().series_dir
    except Exception:  # noqa: BLE001 - no active series: nothing to read
        return None
    return root if (root / ".fcc").is_dir() else None


def _open_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return con
    except sqlite3.Error:
        return None


def _delegations(root: Path) -> tuple[list[dict], list[str]]:
    """(delegation rows, problems). One row per (delegation, budget)."""
    from lib.production_control import contract, policy
    try:
        proj = policy.load_project(root)
    except policy.ConfigError as exc:
        return [], [str(exc)]
    anchor, _apol, _insecure = policy.resolve_anchor(policy.machine_policy())
    recs = contract.scan_store(proj.owner_store, proj.id, anchor)
    problems = [f"{r.kind} {r.path.name if r.path else r.id}: {'; '.join(r.problems)}" for r in recs if not r.valid]
    valid = [r for r in recs if r.valid]
    revoked: dict[str, str] = {}
    for r in valid:
        if r.kind == "revocation":
            for rid in r.data.get("revokes", []):
                revoked.setdefault(str(rid), r.id)
    for r in valid:
        for rid in r.data.get("supersedes", []) if r.kind == "delegation" else []:
            revoked.setdefault(str(rid), f"superseded-by:{r.id}")
    store = _open_ro(proj.control_db)
    if store is None and proj.control_db.is_file():
        raise ControlStoreError(f"{proj.control_db} exists but cannot be read: revocations are unknown, so no "
                                "delegation is trusted")
    if store is not None:
        try:
            for row in store.execute("SELECT id, by_record FROM revoked WHERE project_id=?", (proj.id,)):
                revoked.setdefault(row["id"], row["by_record"])
        except sqlite3.Error as exc:
            raise ControlStoreError(f"{proj.control_db}: revocations cannot be read ({exc}); no delegation is "
                                    "trusted") from exc
        finally:
            store.close()
    now = contract.now_utc()
    out = []
    for r in valid:
        if r.kind != "delegation":
            continue
        d = r.data
        state, why = "active", None
        tp = contract.time_problems(r, now)
        if r.id in revoked:
            by = revoked[r.id]
            state, why = ("superseded", by) if by.startswith("superseded-by:") else ("revoked", by)
        elif tp:
            state, why = "expired", "; ".join(tp)
        for b in contract.budgets_of(d):
            out.append({"delegation_id": r.id, "resource": b["unit"],
                        "operations": ",".join(sorted(b["operations"])) if b["operations"] is not None else "",
                        "limit_amount": b["limit"], "scope_units": json.dumps(d["scope"]["units"]),
                        "issued_at": d.get("issued_at"), "expires_at": d.get("expires_at"),
                        "principal": d.get("principal"), "statement": d.get("statement"),
                        "source": str(r.path) if r.path else None, "state": state, "problems": why})
    return out, problems


def collect(con) -> int:
    """Copy the project's signed budgets and the control store's reservations. Idempotent; reservations are replaced
    wholesale (the control store is their only truth)."""
    root = project_root()
    if root is None:
        return 0
    try:
        rows, _problems = _delegations(root)
    except ControlStoreError:
        with db.tx(con):                                   # no budget at all until the store can be read
            con.execute("DELETE FROM delegation_budget")
        raise
    from lib.production_control import policy
    try:
        project_id = policy.load_project(root).id
    except policy.ConfigError:
        project_id = None
    store = _open_ro(root / ".fcc/instrument/control.db")
    resv: list[sqlite3.Row] | None = None      # None = the store was not readable: keep what is already copied
    if store is not None and project_id:
        try:
            resv = store.execute("SELECT op_id, authority, unit, operation, tool, resource, estimate, actual, consumed, "
                                 "state, attempt, created_at, settled_at FROM reservations WHERE project_id=?",
                                 (project_id,)).fetchall()
        except sqlite3.Error:
            resv = None
        finally:
            store.close()
    with db.tx(con):
        con.execute("DELETE FROM delegation_budget")
        for r in rows:
            con.execute("INSERT OR REPLACE INTO delegation_budget(delegation_id, resource, operations, limit_amount, "
                        "scope_units, issued_at, expires_at, principal, statement, source, state, problems) "
                        "VALUES (:delegation_id,:resource,:operations,:limit_amount,:scope_units,:issued_at,:expires_at,"
                        ":principal,:statement,:source,:state,:problems)", r)
        if resv is not None:
            con.execute("DELETE FROM control_reservation")
            for r in resv:
                con.execute("INSERT OR REPLACE INTO control_reservation VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", tuple(r))
    return len(rows) + len(resv or [])
