-- Production analytics: initial schema.
-- Conventions: timestamps are ISO-8601 UTC text; durations in seconds (REAL).
-- Every value that can be measured, estimated or missing carries a `basis`:
--   'actual'      reported by the provider / measured by our instrumentation
--   'reconciled'  derived from a measured difference (e.g. credit balance before/after)
--   'estimated'   computed from verified pricing and the request parameters (labelled)
--   'unknown'     not available; amount is NULL
-- Nothing is ever invented: NULL means unknown.

CREATE TABLE project (
  id INTEGER PRIMARY KEY,
  code TEXT NOT NULL UNIQUE,              -- stable project code (series.json production_analytics.code)
  title TEXT
);

CREATE TABLE season (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES project(id),
  number INTEGER NOT NULL,
  UNIQUE (project_id, number)
);

-- A production unit, as the project's adapter names it (an episode, a segment, a reusable part, a library bucket for
-- work not tied to one unit). The default adapter has one unit per project.
CREATE TABLE unit (
  id INTEGER PRIMARY KEY,
  season_id INTEGER NOT NULL REFERENCES season(id),
  code TEXT NOT NULL,                     -- the adapter's unit code (default adapter: the project code)
  kind TEXT NOT NULL CHECK (kind IN ('episode','intro','outro','aftershow','library','other')),
  title TEXT,
  status TEXT,                            -- free text production status
  final_duration_s REAL,                  -- delivered duration once mastered
  UNIQUE (season_id, code)
);

CREATE TABLE scene (
  id INTEGER PRIMARY KEY,
  unit_id INTEGER NOT NULL REFERENCES unit(id),
  number INTEGER NOT NULL,
  title TEXT,
  UNIQUE (unit_id, number)
);

CREATE TABLE shot (
  id INTEGER PRIMARY KEY,
  unit_id INTEGER NOT NULL REFERENCES unit(id),
  scene_id INTEGER REFERENCES scene(id),
  code TEXT NOT NULL,                     -- '003' (clips such as '003A' live on attempt.clip)
  description TEXT,
  status TEXT,
  UNIQUE (unit_id, code)
);

-- Descriptive features used to compare models / shot types (e.g. which shot types need more attempts).
-- Filled from manifests/plans; NULL = unknown.
CREATE TABLE shot_feature (
  shot_id INTEGER NOT NULL REFERENCES shot(id),
  clip TEXT NOT NULL DEFAULT '',          -- '' = whole shot
  name TEXT NOT NULL,                     -- 'class','speakers','location','camera','tail_frame','motion',...
  value TEXT,
  source TEXT,
  PRIMARY KEY (shot_id, clip, name)
);

-- One row per generation / processing operation, successful or not.
CREATE TABLE attempt (
  id INTEGER PRIMARY KEY,
  natural_key TEXT NOT NULL UNIQUE,       -- idempotency key, e.g. 'kling:<generationId>', 'tool:<call_id>'
  provider TEXT NOT NULL,                 -- 'kling','fal','comfyui','elevenlabs','qwen3-tts','resolve','ffmpeg','local'
  external_id TEXT,                       -- provider task/request id
  op_type TEXT NOT NULL CHECK (op_type IN
     ('video','reference_image','frame_image','speech','lipsync','composite','music_sfx',
      'render','upscale','audio_mix','image_process','other')),
  model TEXT,
  model_version TEXT,
  unit_id INTEGER REFERENCES unit(id),
  shot_id INTEGER REFERENCES shot(id),
  clip TEXT,                              -- '003A' etc.
  attempt_no INTEGER,
  params_json TEXT,                       -- generation parameters (no secrets)
  requested_duration_s REAL,
  requested_resolution TEXT,
  output_duration_s REAL,
  output_resolution TEXT,
  started_at TEXT,
  finished_at TEXT,
  duration_s REAL,                        -- wall clock of the operation
  duration_basis TEXT NOT NULL DEFAULT 'unknown' CHECK (duration_basis IN ('actual','reconciled','estimated','unknown')),
  status TEXT NOT NULL CHECK (status IN
     ('QUEUED','RUNNING','COMPLETED','ACCEPTED','FAILED','REJECTED','CANCELLED','SUPERSEDED')),
  failure_kind TEXT CHECK (failure_kind IN ('technical','quality','policy') OR failure_kind IS NULL),
  rejection_reason TEXT,
  output_path TEXT,
  source TEXT NOT NULL,                   -- collector that created the row
  provenance TEXT,                        -- where the facts came from (file:line, ledger, …)
  historical INTEGER NOT NULL DEFAULT 0,  -- 1 = imported from records that pre-date live instrumentation
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);
CREATE UNIQUE INDEX attempt_provider_ext ON attempt(provider, external_id) WHERE external_id IS NOT NULL;
CREATE INDEX attempt_unit ON attempt(unit_id);
CREATE INDEX attempt_shot ON attempt(shot_id);
CREATE INDEX attempt_output ON attempt(output_path);

-- Resource consumption of an attempt. Units are never mixed: one row per resource.
CREATE TABLE charge (
  attempt_id INTEGER NOT NULL REFERENCES attempt(id),
  resource TEXT NOT NULL CHECK (resource IN
     ('kling_credits','usd','elevenlabs_chars','gpu_seconds','cpu_seconds')),
  amount REAL,                            -- NULL when unknown
  basis TEXT NOT NULL CHECK (basis IN ('actual','reconciled','estimated','unknown')),
  pricing_id INTEGER REFERENCES pricing(id),
  note TEXT,
  PRIMARY KEY (attempt_id, resource)
);

CREATE TABLE pricing (
  id INTEGER PRIMARY KEY,
  provider TEXT NOT NULL,
  model TEXT,
  unit TEXT NOT NULL,                     -- 'request','second','credit_per_second','month'
  price REAL NOT NULL,
  resource TEXT NOT NULL,                 -- 'usd','kling_credits'
  effective_from TEXT NOT NULL,
  effective_to TEXT,
  conditions TEXT,                        -- e.g. '720p, no audio'
  source TEXT NOT NULL,                   -- document / verification reference
  UNIQUE (provider, model, unit, conditions, effective_from)
);

-- Fixed subscriptions, kept apart from marginal generation cost.
CREATE TABLE subscription (
  id INTEGER PRIMARY KEY,
  provider TEXT NOT NULL,
  plan TEXT,
  monthly_usd REAL,
  started_on TEXT,
  ended_on TEXT,
  source TEXT,
  UNIQUE (provider, plan, started_on)
);

CREATE TABLE asset (
  id INTEGER PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  kind TEXT,                              -- 'video','image','audio','master','other'
  produced_by INTEGER REFERENCES attempt(id),
  registry_id TEXT,                       -- shared/season_01/registry.json asset id, if any
  status TEXT,                            -- DRAFT/REVIEW/APPROVED/LOCKED/REJECTED or free text
  sha256 TEXT,
  bytes INTEGER,
  duration_s REAL,
  resolution TEXT
);

-- Lineage: an attempt consumed these assets (start frame, audio, source clip, references).
CREATE TABLE attempt_input (
  attempt_id INTEGER NOT NULL REFERENCES attempt(id),
  asset_id INTEGER NOT NULL REFERENCES asset(id),
  role TEXT NOT NULL,                     -- 'start_frame','tail_frame','reference','audio','source_video'
  PRIMARY KEY (attempt_id, asset_id, role)
);

-- Where an asset is used. Re-use never copies cost: cost lives on the producing attempt only.
CREATE TABLE asset_use (
  asset_id INTEGER NOT NULL REFERENCES asset(id),
  unit_id INTEGER NOT NULL REFERENCES unit(id),
  shot_id INTEGER REFERENCES shot(id),
  role TEXT NOT NULL,                     -- 'final_clip','master','reused_reference', ...
  PRIMARY KEY (asset_id, unit_id, role)
);

-- Time accounting. Overlaps are allowed in storage; reports use interval unions per category.
CREATE TABLE activity (
  id INTEGER PRIMARY KEY,
  natural_key TEXT NOT NULL UNIQUE,
  category TEXT NOT NULL CHECK (category IN
     ('claude_tool','claude_turn','external_wait','local_compute','owner_wait','session')),
  label TEXT,                             -- tool name / provider / note
  unit_id INTEGER REFERENCES unit(id),
  attempt_id INTEGER REFERENCES attempt(id),
  session_id TEXT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  duration_s REAL,
  basis TEXT NOT NULL CHECK (basis IN ('actual','approximate')),
  source TEXT NOT NULL,
  historical INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX activity_unit ON activity(unit_id, category);
CREATE INDEX activity_time ON activity(started_at);

CREATE TABLE budget (
  id INTEGER PRIMARY KEY,
  scope_type TEXT NOT NULL CHECK (scope_type IN ('project','season','unit','component','provider')),
  scope_code TEXT NOT NULL,               -- project code, unit code or 'unit:component' (legacy rows)
  resource TEXT NOT NULL,                 -- 'kling_credits','usd'
  component TEXT NOT NULL DEFAULT '',     -- e.g. 'lipsync' ('' = all components)
  limit_amount REAL NOT NULL,
  approved_on TEXT,
  approved_statement TEXT,                -- owner's words, verbatim
  source TEXT,
  UNIQUE (scope_type, scope_code, resource, component)
);

-- Manual production decisions (accept/reject) recorded as events, applied idempotently.
CREATE TABLE decision (
  natural_key TEXT PRIMARY KEY,
  attempt_key TEXT NOT NULL,              -- attempt.natural_key or 'ext:<provider>:<prefix>'
  decision TEXT NOT NULL CHECK (decision IN ('ACCEPTED','REJECTED','SUPERSEDED')),
  failure_kind TEXT,
  reason TEXT,
  decided_at TEXT,
  source TEXT NOT NULL
);

-- Restart-safe ingestion: per source file, what has been consumed already.
CREATE TABLE ingest_state (
  source TEXT NOT NULL,
  path TEXT NOT NULL,
  offset INTEGER,                         -- bytes consumed (append-only logs)
  digest TEXT,                            -- content hash (rewritten files)
  updated_at TEXT NOT NULL,
  PRIMARY KEY (source, path)
);
