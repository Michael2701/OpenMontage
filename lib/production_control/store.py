"""Authoritative control store: authority registry with memory and the reservation ledger (ADR-0022, ADR-0023).

One SQLite database (WAL, ``BEGIN IMMEDIATE`` for every check-and-reserve, so concurrent processes cannot reserve the
same remaining budget). In broker mode it lives in the broker's private state directory; in in-process mode it lives
in the project (``.fcc/instrument/control.db``) and is tamper-evident only.

Accounting rule: the agent can consume budget, never free it. ``consumed`` is the estimate while an operation is
reserved, failed or unknown, the provider-reported actual cost when one is known, and 0 only for ``released``
(the instrument itself established that nothing was submitted, or a signed owner reconciliation released it).
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .contract import iso, now_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS records (
  project_id TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT NOT NULL, issued_at TEXT NOT NULL,
  raw BLOB NOT NULL, sig BLOB NOT NULL, first_seen TEXT NOT NULL,
  PRIMARY KEY (project_id, id, sha256));
CREATE TABLE IF NOT EXISTS revoked (
  project_id TEXT NOT NULL, id TEXT NOT NULL, by_record TEXT NOT NULL, at TEXT NOT NULL,
  PRIMARY KEY (project_id, id));
CREATE TABLE IF NOT EXISTS reservations (
  op_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, op_key TEXT NOT NULL, authority TEXT NOT NULL,
  unit TEXT NOT NULL, operation TEXT NOT NULL, tool TEXT NOT NULL, resource TEXT NOT NULL,
  estimate REAL NOT NULL, actual REAL, consumed REAL NOT NULL, state TEXT NOT NULL, attempt INTEGER NOT NULL,
  created_at TEXT NOT NULL, settled_at TEXT, detail TEXT NOT NULL DEFAULT '{}',
  UNIQUE (project_id, op_key));
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, project_id TEXT NOT NULL, op_id TEXT,
  event TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}');
"""

STATES = ("reserved", "completed", "failed", "unknown", "released")
OPEN_STATES = ("reserved", "unknown")


class StoreError(Exception):
    pass


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.con = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
            self.con.row_factory = sqlite3.Row
            self.con.execute("PRAGMA journal_mode=WAL")
            self.con.execute("PRAGMA busy_timeout=30000")
            self.con.executescript(SCHEMA)
            ok = self.con.execute("PRAGMA quick_check").fetchone()[0]
        except sqlite3.DatabaseError as e:
            raise StoreError(f"control store {self.path} is unreadable ({e}); paid operations are refused") from e
        if ok != "ok":
            raise StoreError(f"control store {self.path} failed its integrity check ({ok})")
        self._ensure_identity()

    def _ensure_identity(self) -> None:
        row = self.con.execute("SELECT value FROM meta WHERE key='store_id'").fetchone()
        if row is None:
            self.con.execute("INSERT OR IGNORE INTO meta VALUES ('store_id', ?)", (uuid.uuid4().hex,))
            self.con.execute("INSERT OR IGNORE INTO meta VALUES ('created_at', ?)", (iso(now_utc()),))

    @property
    def store_id(self) -> str:
        return self.con.execute("SELECT value FROM meta WHERE key='store_id'").fetchone()[0]

    def close(self) -> None:
        self.con.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.con.execute("BEGIN IMMEDIATE")
        try:
            yield self.con
        except BaseException:
            self.con.execute("ROLLBACK")
            raise
        else:
            self.con.execute("COMMIT")

    # ------------------------------------------------------------------ registry

    def remember(self, project_id: str, rec: Any) -> None:
        """Remember a VALID signed record forever (content-addressed). Revocations are applied permanently."""
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO records VALUES (?,?,?,?,?,?,?,?)",
                      (project_id, rec.id, rec.kind, rec.sha256, rec.issued_at, rec.raw, rec.sig, iso(now_utc())))
            if rec.kind == "revocation":
                for rid in rec.data.get("revokes", []):
                    c.execute("INSERT OR IGNORE INTO revoked VALUES (?,?,?,?)", (project_id, str(rid), rec.id,
                                                                                 iso(now_utc())))
            if rec.kind == "delegation":
                for rid in rec.data.get("supersedes", []) or []:
                    c.execute("INSERT OR IGNORE INTO revoked VALUES (?,?,?,?)", (project_id, str(rid),
                                                                                 f"superseded-by:{rec.id}",
                                                                                 iso(now_utc())))

    def remembered(self, project_id: str) -> list[sqlite3.Row]:
        return self.con.execute("SELECT * FROM records WHERE project_id=?", (project_id,)).fetchall()

    def revoked_ids(self, project_id: str) -> dict[str, str]:
        return {r["id"]: r["by_record"] for r in
                self.con.execute("SELECT id, by_record FROM revoked WHERE project_id=?", (project_id,))}

    # ------------------------------------------------------------------ ledger

    def consumed(self, c: sqlite3.Connection, project_id: str, authority: str, resource: str,
                 operations: list[str] | None = None) -> float:
        q = "SELECT COALESCE(SUM(consumed),0) FROM reservations WHERE project_id=? AND authority=? AND resource=?"
        args: list[Any] = [project_id, authority, resource]
        if operations is not None:
            q += f" AND operation IN ({','.join('?' * len(operations)) or 'NULL'})"
            args += operations
        return float(c.execute(q, args).fetchone()[0])

    def attempts(self, c: sqlite3.Connection, project_id: str, authority: str, unit: str, operation: str) -> int:
        return int(c.execute("SELECT COUNT(*) FROM reservations WHERE project_id=? AND authority=? AND unit=? AND "
                             "operation=? AND state != 'released'", (project_id, authority, unit, operation))
                   .fetchone()[0])

    def by_key(self, c: sqlite3.Connection, project_id: str, op_key: str) -> sqlite3.Row | None:
        return c.execute("SELECT * FROM reservations WHERE project_id=? AND op_key=?", (project_id, op_key)).fetchone()

    def get(self, op_id: str) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM reservations WHERE op_id=?", (op_id,)).fetchone()

    def insert(self, c: sqlite3.Connection, **r: Any) -> str:
        op_id = r.get("op_id") or ("op-" + uuid.uuid4().hex[:16])
        c.execute("INSERT INTO reservations (op_id, project_id, op_key, authority, unit, operation, tool, resource, "
                  "estimate, actual, consumed, state, attempt, created_at, settled_at, detail) "
                  "VALUES (?,?,?,?,?,?,?,?,?,NULL,?,'reserved',?,?,NULL,?)",
                  (op_id, r["project_id"], r["op_key"], r["authority"], r["unit"], r["operation"], r["tool"],
                   r["resource"], float(r["estimate"]), float(r["estimate"]), int(r["attempt"]), iso(now_utc()),
                   json.dumps(r.get("detail") or {}, sort_keys=True, default=str)))
        self.event(c, r["project_id"], op_id, "reserve", {"estimate": r["estimate"], "unit": r["unit"],
                                                          "operation": r["operation"], "authority": r["authority"]})
        return op_id

    def settle(self, op_id: str, state: str, actual: float | None = None, detail: dict[str, Any] | None = None,
               allow_from: tuple[str, ...] = OPEN_STATES + ("failed",)) -> sqlite3.Row:
        """Move a reservation to its final state. Never frees budget except for state 'released'."""
        if state not in STATES:
            raise StoreError(f"unknown state {state!r}")
        with self.tx() as c:
            row = c.execute("SELECT * FROM reservations WHERE op_id=?", (op_id,)).fetchone()
            if row is None:
                raise StoreError(f"no reservation {op_id}")
            if row["state"] not in allow_from:
                raise StoreError(f"reservation {op_id} is {row['state']}; cannot move to {state}")
            est = float(row["estimate"])
            if state == "released":
                consumed = 0.0
            elif state == "completed" and actual is not None:
                consumed = float(actual)
            else:
                consumed = max(est, float(actual)) if actual is not None else est
            d = json.loads(row["detail"] or "{}")
            d.update(detail or {})
            c.execute("UPDATE reservations SET state=?, actual=?, consumed=?, settled_at=?, detail=? WHERE op_id=?",
                      (state, actual, consumed, iso(now_utc()), json.dumps(d, sort_keys=True, default=str), op_id))
            self.event(c, row["project_id"], op_id, f"settle:{state}", {"actual": actual, "consumed": consumed,
                                                                        **(detail or {})})
            return c.execute("SELECT * FROM reservations WHERE op_id=?", (op_id,)).fetchone()

    def note(self, op_id: str, **detail: Any) -> None:
        """Merge facts the instrument learns DURING execution (provider job id, provider-reported cost) into the
        reservation, so recovery never depends on a tool ledger the caller can write."""
        with self.tx() as c:
            row = c.execute("SELECT detail, project_id FROM reservations WHERE op_id=?", (op_id,)).fetchone()
            if row is None:
                return
            d = json.loads(row["detail"] or "{}")
            d.update(detail)
            c.execute("UPDATE reservations SET detail=? WHERE op_id=?", (json.dumps(d, sort_keys=True, default=str),
                                                                        op_id))
            self.event(c, row["project_id"], op_id, "note", detail)

    def event(self, c: sqlite3.Connection, project_id: str, op_id: str | None, event: str,
              detail: dict[str, Any]) -> None:
        c.execute("INSERT INTO events (at, project_id, op_id, event, detail) VALUES (?,?,?,?,?)",
                  (iso(now_utc()), project_id, op_id, event, json.dumps(detail, sort_keys=True, default=str)))

    def log(self, project_id: str, event: str, detail: dict[str, Any], op_id: str | None = None) -> None:
        with self.tx() as c:
            self.event(c, project_id, op_id, event, detail)

    def reservations(self, project_id: str) -> list[sqlite3.Row]:
        return self.con.execute("SELECT * FROM reservations WHERE project_id=? ORDER BY rowid",
                                (project_id,)).fetchall()

    def summary(self, project_id: str) -> dict[str, Any]:
        rows = self.reservations(project_id)
        by_auth: dict[str, dict[str, float]] = {}
        for r in rows:
            by_auth.setdefault(r["authority"], {}).setdefault(r["resource"], 0.0)
            by_auth[r["authority"]][r["resource"]] += float(r["consumed"])
        states: dict[str, int] = {}
        for r in rows:
            states[r["state"]] = states.get(r["state"], 0) + 1
        units: dict[str, dict[str, Any]] = {}
        for r in rows:
            u = units.setdefault(r["unit"], {"completed": 0, "failed": 0, "open": 0, "released": 0})
            key = {"completed": "completed", "failed": "failed", "released": "released"}.get(r["state"], "open")
            u[key] += 1
            u["last_op"] = r["op_id"]
            arts = (json.loads(r["detail"] or "{}") or {}).get("artifacts") or []
            if r["state"] == "completed" and arts:
                u["last_output"] = arts[0]
        return {"store_id": self.store_id, "operations": len(rows), "states": states, "consumed": by_auth,
                "units": units}
