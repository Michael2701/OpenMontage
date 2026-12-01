-- migrate: no-fk
-- Project-agnostic analytics (additive; no data is lost).
--  * unit.kind is no longer fixed by the schema: the project's adapter lists its kinds (adapter.unit_kinds()), the
--    code validates them.
--  * charge.resource is free text: a new provider needs no migration.
--  * delegation_budget / control_reservation: budgets come ONLY from signed delegations (owner records) and spend from
--    the production-control store (.fcc/instrument/control.db); the `control` collector copies both here.
-- Tables are rebuilt the SQLite way (new table, copy, drop, rename) with foreign keys off (see db.migrate).
CREATE TABLE unit_new (
  id INTEGER PRIMARY KEY,
  season_id INTEGER NOT NULL REFERENCES season(id),
  code TEXT NOT NULL,
  kind TEXT NOT NULL,
  title TEXT,
  status TEXT,
  final_duration_s REAL,
  UNIQUE (season_id, code)
);
INSERT INTO unit_new(id, season_id, code, kind, title, status, final_duration_s)
  SELECT id, season_id, code, kind, title, status, final_duration_s FROM unit;
DROP TABLE unit;
ALTER TABLE unit_new RENAME TO unit;

CREATE TABLE charge_new (
  attempt_id INTEGER NOT NULL REFERENCES attempt(id),
  resource TEXT NOT NULL,
  amount REAL,
  basis TEXT NOT NULL CHECK (basis IN ('actual','reconciled','estimated','unknown')),
  pricing_id INTEGER REFERENCES pricing(id),
  note TEXT,
  PRIMARY KEY (attempt_id, resource)
);
INSERT INTO charge_new(attempt_id, resource, amount, basis, pricing_id, note)
  SELECT attempt_id, resource, amount, basis, pricing_id, note FROM charge;
DROP TABLE charge;
ALTER TABLE charge_new RENAME TO charge;

CREATE TABLE delegation_budget (
  delegation_id TEXT NOT NULL,
  resource TEXT NOT NULL,
  operations TEXT NOT NULL DEFAULT '',     -- comma-separated operation filter; '' = every operation
  limit_amount REAL NOT NULL,
  scope_units TEXT NOT NULL,               -- JSON list of unit patterns the delegation covers
  issued_at TEXT,
  expires_at TEXT,
  principal TEXT,
  statement TEXT,                          -- the delegation's own words (owner statement), verbatim
  source TEXT,                             -- record file
  state TEXT NOT NULL DEFAULT 'active',    -- active | expired | revoked | superseded | invalid
  problems TEXT,
  PRIMARY KEY (delegation_id, resource, operations)
);

CREATE TABLE control_reservation (
  op_id TEXT PRIMARY KEY,
  authority TEXT NOT NULL,                 -- the delegation id
  unit TEXT NOT NULL,                      -- the project's own unit id (FCC unit)
  operation TEXT NOT NULL,
  tool TEXT NOT NULL,
  resource TEXT NOT NULL,
  estimate REAL NOT NULL,
  actual REAL,
  consumed REAL NOT NULL,
  state TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  settled_at TEXT
);
CREATE INDEX control_reservation_auth ON control_reservation(authority, resource);
