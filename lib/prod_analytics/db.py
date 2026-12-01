"""SQLite store for production analytics: connection, migrations, idempotent upserts.

The database is a derived, rebuildable index over the production pipeline's own records (tool event logs,
provider job ledgers, provenance sidecars, Claude Code hook logs). Source records are never modified.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from lib.paths import PROJECTS_DIR

MIGRATIONS = Path(__file__).resolve().parent / "migrations"


def db_path() -> Path:
    """OM_ANALYTICS_DB, else <active series>/analytics/<analytics.db_filename> (series.json + production_settings)."""
    from lib import production_settings
    from . import series_root
    override = series_root.getenv("OM_ANALYTICS_DB", "LEGACY_ANALYTICS_DB")
    if override:
        return Path(override)
    return series_root.require().analytics_dir / production_settings.get("analytics.db_filename")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=30, isolation_level=None)  # autocommit; explicit BEGIN in tx()
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=30000")
    migrate(con)
    return con


def migrate(con: sqlite3.Connection) -> list[str]:
    con.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    done = {r[0] for r in con.execute("SELECT name FROM schema_migrations")}
    applied = []
    for f in sorted(MIGRATIONS.glob("*.sql")):
        if f.name in done:
            continue
        text = f.read_text()
        rebuild = text.lstrip().startswith("-- migrate: no-fk")   # table rebuilds: foreign keys off for the transaction
        if rebuild:
            con.execute("PRAGMA foreign_keys=OFF")           # a no-op inside a transaction, so it comes first
        try:
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT 1 FROM schema_migrations WHERE name=?", (f.name,)).fetchone():
                con.execute("COMMIT")                 # another process applied it while we waited for the lock
                continue
            try:
                for stmt in _split_sql(text):
                    con.execute(stmt)
                if rebuild:
                    bad = con.execute("PRAGMA foreign_key_check").fetchall()
                    if bad:
                        raise sqlite3.IntegrityError(f"{f.name}: foreign key violations after the rebuild: {len(bad)}")
                con.execute("INSERT INTO schema_migrations VALUES (?, ?)", (f.name, now()))
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        finally:
            if rebuild:
                con.execute("PRAGMA foreign_keys=ON")
        applied.append(f.name)
    return applied


def _split_sql(text: str) -> list[str]:
    """Split a migration into statements; sqlite3.complete_statement handles quotes and comments correctly."""
    out, buf = [], ""
    for line in text.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            stmt = "\n".join(l for l in buf.splitlines() if not l.strip().startswith("--")).strip()
            if stmt.rstrip(";").strip():
                out.append(stmt)
            buf = ""
    if buf.strip() and "\n".join(l for l in buf.splitlines() if not l.strip().startswith("--")).strip():
        raise ValueError(f"incomplete SQL statement at end of migration: {buf[:120]!r}")
    return out


@contextmanager
def tx(con: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------- hierarchy

def ensure_project(con, code: str | None = None, title: str | None = None) -> int:
    """The project row: code and title come from series.json (production_analytics.code / .title; default the folder
    name) unless given."""
    if code is None:
        from . import adapter, series_root
        code = adapter.project_code()
        title = title or (series_root.CONFIG.title if series_root.CONFIG else code)
    con.execute("INSERT OR IGNORE INTO project(code, title) VALUES (?, ?)", (code, title or code))
    return con.execute("SELECT id FROM project WHERE code=?", (code,)).fetchone()[0]


def ensure_season(con, number: int, project: str | None = None) -> int:
    pid = ensure_project(con, project)
    con.execute("INSERT OR IGNORE INTO season(project_id, number) VALUES (?, ?)", (pid, number))
    return con.execute("SELECT id FROM season WHERE project_id=? AND number=?", (pid, number)).fetchone()[0]


def ensure_unit(con, code: str, season: int = 1, kind: str | None = None) -> int:
    """The unit row. Its kind is the given one, else the adapter's reading of the code; it must be one of the
    adapter's unit_kinds() (the schema no longer fixes the list)."""
    from . import adapter
    sid = ensure_season(con, season)
    row = con.execute("SELECT id FROM unit WHERE season_id=? AND code=?", (sid, code)).fetchone()
    if row:
        return row[0]
    kind = adapter.validate_kind(kind or adapter.kind_of(code))
    con.execute("INSERT INTO unit(season_id, code, kind) VALUES (?, ?, ?)", (sid, code, kind))
    return con.execute("SELECT id FROM unit WHERE season_id=? AND code=?", (sid, code)).fetchone()[0]


def ensure_scene(con, unit_id: int, number: int) -> int:
    con.execute("INSERT OR IGNORE INTO scene(unit_id, number) VALUES (?, ?)", (unit_id, number))
    return con.execute("SELECT id FROM scene WHERE unit_id=? AND number=?", (unit_id, number)).fetchone()[0]


def ensure_shot(con, unit_id: int, code: str, scene_no: int | None = None, description: str | None = None) -> int:
    con.execute("INSERT OR IGNORE INTO shot(unit_id, code) VALUES (?, ?)", (unit_id, code))
    sid = con.execute("SELECT id FROM shot WHERE unit_id=? AND code=?", (unit_id, code)).fetchone()[0]
    if scene_no is not None:
        con.execute("UPDATE shot SET scene_id=? WHERE id=?", (ensure_scene(con, unit_id, scene_no), sid))
    if description:
        con.execute("UPDATE shot SET description=COALESCE(description, ?) WHERE id=?", (description, sid))
    return sid


# ---------------------------------------------------------------- attempts / charges

ATTEMPT_COLS = ("provider", "external_id", "op_type", "model", "model_version", "unit_id", "shot_id", "clip",
                "attempt_no", "params_json", "requested_duration_s", "requested_resolution", "output_duration_s",
                "output_resolution", "started_at", "finished_at", "duration_s", "duration_basis", "status",
                "failure_kind", "rejection_reason", "output_path", "source", "provenance", "historical",
                "mode", "prompt_sha", "prompt_version", "inputs_fingerprint", "changes_json", "failure_code",
                "failure_observed", "failure_hypothesis")

# A status reached by a later fact must not be undone by re-ingesting an earlier one.
_STATUS_RANK = {"QUEUED": 0, "RUNNING": 1, "COMPLETED": 2, "FAILED": 3, "CANCELLED": 3,
                "ACCEPTED": 4, "REJECTED": 4, "SUPERSEDED": 5}


def upsert_attempt(con, natural_key: str, **fields: Any) -> int:
    """Insert or merge an attempt. Non-NULL incoming values fill/overwrite; status only moves forward."""
    for k in ("params_json", "inputs_fingerprint", "changes_json"):
        if k in fields and not isinstance(fields[k], (str, type(None))):
            fields[k] = json.dumps(fields[k], sort_keys=True, default=str)
    unknown = set(fields) - set(ATTEMPT_COLS)
    if unknown:
        raise ValueError(f"unknown attempt fields {unknown}")
    row = con.execute("SELECT id, status FROM attempt WHERE natural_key=?", (natural_key,)).fetchone()
    if row is None and fields.get("external_id"):
        row = con.execute("SELECT id, status FROM attempt WHERE provider=? AND external_id=?",
                          (fields.get("provider"), fields["external_id"])).fetchone()
    if row is None:
        cols = ["natural_key"] + list(fields)
        con.execute(f"INSERT INTO attempt({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                    [natural_key] + list(fields.values()))
        return con.execute("SELECT id FROM attempt WHERE natural_key=?", (natural_key,)).fetchone()[0]
    aid, cur = row
    upd = {k: v for k, v in fields.items() if v is not None}
    if "status" in upd and _STATUS_RANK.get(upd["status"], 0) < _STATUS_RANK.get(cur, 0):
        upd.pop("status")
        upd.pop("failure_kind", None)
        upd.pop("rejection_reason", None)
    if upd:
        sets = ",".join(f"{k}=?" for k in upd) + ",updated_at=?"
        con.execute(f"UPDATE attempt SET {sets} WHERE id=?", list(upd.values()) + [now(), aid])
    return aid


_BASIS_RANK = {"unknown": 0, "estimated": 1, "reconciled": 2, "actual": 3}


def set_charge(con, attempt_id: int, resource: str, amount: float | None, basis: str,
               note: str | None = None, pricing_id: int | None = None) -> None:
    """One row per (attempt, resource). A better-founded basis replaces a weaker one, never the reverse."""
    cur = con.execute("SELECT basis FROM charge WHERE attempt_id=? AND resource=?", (attempt_id, resource)).fetchone()
    if amount is None:
        basis = "unknown"
    if cur and _BASIS_RANK[cur[0]] > _BASIS_RANK[basis]:
        return
    con.execute("INSERT OR REPLACE INTO charge(attempt_id, resource, amount, basis, pricing_id, note) "
                "VALUES (?,?,?,?,?,?)", (attempt_id, resource, amount, basis, pricing_id, note))


def ensure_asset(con, path: str, kind: str | None = None, produced_by: int | None = None, **extra: Any) -> int:
    con.execute("INSERT OR IGNORE INTO asset(path, kind) VALUES (?, ?)", (path, kind))
    aid = con.execute("SELECT id FROM asset WHERE path=?", (path,)).fetchone()[0]
    upd = {k: v for k, v in dict(kind=kind, produced_by=produced_by, **extra).items() if v is not None}
    if upd:
        con.execute(f"UPDATE asset SET {','.join(f'{k}=?' for k in upd)} WHERE id=?", list(upd.values()) + [aid])
    return aid


def link_input(con, attempt_id: int, path: str, role: str) -> None:
    con.execute("INSERT OR IGNORE INTO attempt_input VALUES (?,?,?)", (attempt_id, ensure_asset(con, path), role))


def upsert_activity(con, natural_key: str, **f: Any) -> None:
    cols = ["natural_key"] + list(f)
    con.execute(f"INSERT INTO activity({','.join(cols)}) VALUES ({','.join('?' * len(cols))}) "
                f"ON CONFLICT(natural_key) DO UPDATE SET " + ",".join(f"{k}=excluded.{k}" for k in f),
                [natural_key] + list(f.values()))


# ---------------------------------------------------------------- ingest state

def get_state(con, source: str, path: str) -> sqlite3.Row | None:
    return con.execute("SELECT * FROM ingest_state WHERE source=? AND path=?", (source, path)).fetchone()


def set_state(con, source: str, path: str, offset: int | None = None, digest: str | None = None) -> None:
    con.execute("INSERT OR REPLACE INTO ingest_state VALUES (?,?,?,?,?)", (source, path, offset, digest, now()))
