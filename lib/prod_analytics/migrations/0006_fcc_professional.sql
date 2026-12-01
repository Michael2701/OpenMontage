-- FilmCrewCodex professional telemetry (FCC ADR-0030), ingested from controlled projects by sources/fcc.py.
-- Additive only: no existing table changes. Sources, in this order of authority:
--   FCC's own records (state, review ledger + records, gate log, owner records) — authoritative, never copied back;
--   FCC portable events (.fcc/telemetry/events.jsonl, schema fcc.event@1) — skills, agents, denials, sessions, prompts;
--   Claude Code transcripts — token usage per model message (claude_usage), already the source of tool timings.
-- Every derived classification carries its basis: 'recorded' (stated in a record), 'derived' (computed from records
-- by a documented rule), 'inferred' (heuristic, labelled). NULL = unknown. Nothing is invented for periods before
-- FilmCrewCodex was installed (fcc_project.installed_at).

CREATE TABLE fcc_project (
  id INTEGER PRIMARY KEY,
  root TEXT NOT NULL UNIQUE,
  project_id TEXT,
  director TEXT,                          -- project.json authority.director
  installed_at TEXT,                      -- .fcc/install.json installed_at, else the earliest FCC record
  installed_at_basis TEXT,
  fcc_version TEXT,
  library_sha256 TEXT,                    -- skill library currently installed (skills_manifest.json)
  updated_at TEXT
);

-- Skill library versions as installed (skills_manifest.json), one row per (library, skill).
CREATE TABLE fcc_skill_version (
  library_sha256 TEXT NOT NULL,
  skill TEXT NOT NULL,
  skill_sha256 TEXT NOT NULL,
  version TEXT,
  kind TEXT,                              -- 'skill' | 'workflow'
  requires_json TEXT,                     -- workflows: required skills (deterministic, from fcc-requires)
  requires_mode TEXT,                     -- 'all' | 'per-stage'
  fcc_version TEXT,
  first_seen_at TEXT NOT NULL,
  PRIMARY KEY (library_sha256, skill)
);

-- Portable events, deduplicated by event_id (replays and duplicate hook calls collapse).
CREATE TABLE fcc_event (
  event_id TEXT PRIMARY KEY,
  fcc_project_id INTEGER NOT NULL REFERENCES fcc_project(id),
  type TEXT NOT NULL,
  ts TEXT NOT NULL,
  session_id TEXT,
  agent_id TEXT,
  agent_type TEXT,
  skill TEXT,
  skill_sha256 TEXT,
  skill_version TEXT,
  skill_kind TEXT,
  invocation TEXT,                        -- 'model' | 'explicit'
  tool_use_id TEXT,
  packet TEXT,
  gate TEXT,
  tool TEXT,
  denied INTEGER,
  fcc_unit TEXT,
  unit_id INTEGER REFERENCES unit(id),
  shot_id INTEGER REFERENCES shot(id),
  start_source TEXT,
  fcc_version TEXT,
  library_sha256 TEXT,
  payload_json TEXT NOT NULL,
  ingested_at TEXT NOT NULL
);
CREATE INDEX fcc_event_type ON fcc_event(type, ts);
CREATE INDEX fcc_event_session ON fcc_event(session_id, ts);

-- Lines that could not be ingested (malformed JSON, unknown schema, missing fields): kept visible, never dropped.
CREATE TABLE fcc_ingest_issue (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL,
  path TEXT NOT NULL,
  line_no INTEGER,
  raw_sha256 TEXT NOT NULL,
  problem TEXT NOT NULL,
  seen_at TEXT NOT NULL,
  UNIQUE (source, path, raw_sha256)
);

-- Hook-side gate decisions (FCC state/gates.jsonl), allowed and denied.
CREATE TABLE fcc_gate (
  natural_key TEXT PRIMARY KEY,
  fcc_project_id INTEGER NOT NULL REFERENCES fcc_project(id),
  at TEXT NOT NULL,
  gate TEXT,
  allowed INTEGER NOT NULL,
  capability TEXT,
  fcc_unit TEXT,
  unit_id INTEGER REFERENCES unit(id),
  shot_id INTEGER REFERENCES shot(id),
  clip TEXT,
  estimate REAL,
  authority TEXT,
  stage TEXT,                             -- the stage the denial routes to
  reasons TEXT,
  session_id TEXT,
  tool TEXT,
  category TEXT NOT NULL CHECK (category IN
     ('financial_authorization','technical_validation','professional_judgment','consent','owner_acceptance',
      'configuration','allowed','other'))
);

-- Independent reviews (FCC review ledger + review records).
CREATE TABLE fcc_review (
  natural_key TEXT PRIMARY KEY,           -- <project>:<packet>:<record sha>
  fcc_project_id INTEGER NOT NULL REFERENCES fcc_project(id),
  packet TEXT NOT NULL,
  captured_at TEXT,
  fcc_unit TEXT,
  unit_id INTEGER REFERENCES unit(id),
  shot_id INTEGER REFERENCES shot(id),
  clip TEXT,
  verdict TEXT,
  blocking INTEGER,
  dimensions_json TEXT,                   -- {dimension: verdict}
  n_findings INTEGER,
  record_path TEXT,
  in_ledger INTEGER NOT NULL DEFAULT 0,   -- 1 = counted in the integrity-chained ledger
  agent_id TEXT,                          -- from the agent.stopped event, when present
  duration_s REAL,                        -- agent.requested → agent.stopped (hook events), else the reviewer's own
  duration_basis TEXT,                    -- transcript span; NULL when not linked
  tokens_in INTEGER,
  tokens_out INTEGER,
  tokens_basis TEXT                       -- 'actual' (linked subagent transcript) | NULL
);

-- One row per finding line of a review record (F1–F5, foundation/fcc-findings.md).
CREATE TABLE fcc_finding (
  natural_key TEXT PRIMARY KEY,
  review_key TEXT NOT NULL REFERENCES fcc_review(natural_key),
  seq INTEGER NOT NULL,
  dimension TEXT,
  dimension_verdict TEXT,
  discipline TEXT,
  class TEXT NOT NULL CHECK (class IN ('F1','F2','F3','F4','F5')),
  blocking INTEGER NOT NULL,
  title TEXT,
  rule_ids TEXT,                          -- CK-/CI-/decision ids cited
  origin TEXT,
  fix TEXT,
  defect_key TEXT NOT NULL
);

-- Production defects, deduplicated across reviewers/validators by item + rule (fcc-findings "Writing a good finding" 5).
CREATE TABLE fcc_defect (
  defect_key TEXT PRIMARY KEY,
  fcc_project_id INTEGER NOT NULL REFERENCES fcc_project(id),
  fcc_unit TEXT,
  unit_id INTEGER REFERENCES unit(id),
  shot_id INTEGER REFERENCES shot(id),
  clip TEXT,
  discipline TEXT,
  origin TEXT,
  title TEXT,
  rule_ids TEXT,
  max_class TEXT,
  -- confirmed = resolution validated (a revalidated correction or a later passing review); acted_on = a correction or
  -- decision addressed it without validation evidence; suspected = reported, nothing recorded against it
  classification TEXT NOT NULL CHECK (classification IN
     ('confirmed','acted_on','suspected','recommendation','subjective','false_positive','intentional','unresolved')),
  classification_basis TEXT NOT NULL,
  first_detected_at TEXT,                 -- review capture time; NULL when the records carry no detection time
  first_observed_at TEXT,                 -- first seen by analytics (an upper bound for author-found defects)
  detection_stage TEXT,                   -- 'independent_review' | 'author_or_validator' | ...
  detected_before_paid INTEGER,           -- 1/0 vs the first real paid attempt of the clip; NULL = no paid attempt yet or unknown
  n_detections INTEGER NOT NULL DEFAULT 1,
  correction_key TEXT,
  decision_key TEXT,                      -- a decision that cites this finding in its grounds (resolution by decision)
  resolution TEXT,
  resolved_at TEXT
);

-- Corrections (FCC production state open_corrections), with every status observed.
CREATE TABLE fcc_correction (
  natural_key TEXT PRIMARY KEY,
  fcc_project_id INTEGER NOT NULL REFERENCES fcc_project(id),
  correction_id TEXT NOT NULL,
  fcc_unit TEXT,
  unit_id INTEGER REFERENCES unit(id),
  shot_id INTEGER REFERENCES shot(id),
  clip TEXT,
  origin TEXT,
  discipline TEXT,
  artifact TEXT,
  finding TEXT,
  correction TEXT,
  status TEXT,
  resolution TEXT,
  attempts INTEGER,
  linked_reviews TEXT,
  outcome TEXT NOT NULL CHECK (outcome IN ('confirmed','unconfirmed','failed','open','no_defect','escalated')),
  outcome_basis TEXT NOT NULL,
  state_path TEXT,                        -- the state file it was read from
  removed INTEGER NOT NULL DEFAULT 0,     -- 1 = no longer in that state file
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL
);
CREATE TABLE fcc_correction_status (
  natural_key TEXT NOT NULL REFERENCES fcc_correction(natural_key),
  status TEXT NOT NULL,
  first_observed_at TEXT NOT NULL,
  PRIMARY KEY (natural_key, status)
);

-- Consequential professional decisions (FCC production state decisions_applied).
CREATE TABLE fcc_decision (
  natural_key TEXT PRIMARY KEY,
  fcc_project_id INTEGER NOT NULL REFERENCES fcc_project(id),
  decision_id TEXT,
  decided_on TEXT,
  fcc_unit TEXT,
  unit_id INTEGER REFERENCES unit(id),
  shot_id INTEGER REFERENCES shot(id),
  clip TEXT,
  discipline TEXT,
  skills TEXT,
  summary TEXT,
  supersedes TEXT,
  has_alternatives INTEGER NOT NULL,
  has_evidence INTEGER NOT NULL,
  has_rationale INTEGER NOT NULL,
  delegation TEXT,
  finding_refs TEXT,                      -- "<packet> [<dimension>] F<n>" cited in the decision's own grounds
  first_seen_at TEXT NOT NULL
);

-- Human interventions: escalations, signed owner records, recorded owner instructions.
CREATE TABLE fcc_intervention (
  natural_key TEXT PRIMARY KEY,
  fcc_project_id INTEGER NOT NULL REFERENCES fcc_project(id),
  kind TEXT NOT NULL CHECK (kind IN ('escalation','owner_record','owner_instruction')),
  at TEXT,
  fcc_unit TEXT,
  unit_id INTEGER REFERENCES unit(id),
  reason TEXT NOT NULL,                   -- classified reason (TELEMETRY.md §Interventions)
  reserved_basis TEXT,
  classification TEXT NOT NULL CHECK (classification IN ('required','avoidable','unclassified')),
  classification_rule TEXT NOT NULL,
  status TEXT,
  ref TEXT,
  summary TEXT,
  state_path TEXT,
  removed INTEGER NOT NULL DEFAULT 0
);

-- Claude model messages, one row per message id (transcripts repeat a message once per content block, and a
-- resumed session repeats earlier messages: both collapse on the id). Subagent transcripts are separate rows, never
-- part of the parent's numbers.
CREATE TABLE claude_usage (
  message_id TEXT PRIMARY KEY,
  session_id TEXT,
  agent_file TEXT,                        -- subagent transcript stem, NULL for the main session
  model TEXT,
  ts TEXT,
  input_tokens INTEGER,
  output_tokens INTEGER,
  cache_read_tokens INTEGER,
  cache_creation_tokens INTEGER,
  attribution_skill TEXT,                 -- Claude Code's own attribution: the skill active when the message ran
  source TEXT NOT NULL
);
CREATE INDEX claude_usage_session ON claude_usage(session_id);
