-- Continuous optimization: experiments, reversible configuration versions,
-- an evidence-backed knowledge base and saved analysis reports. Nothing here changes production by itself.

-- Versioned production configuration (prompt templates, model choice, durations, lip-sync and render settings),
-- so an accepted optimization can be reverted to the exact previous configuration.
CREATE TABLE config_version (
  id INTEGER PRIMARY KEY,
  component TEXT NOT NULL,                -- 'kling_prompting','reference_prep','lipsync','tts','render','scheduling',...
  version TEXT NOT NULL,                  -- 'v1', 'v2', ...
  content_json TEXT NOT NULL,             -- the settings / template text, verbatim
  effective_from TEXT NOT NULL,
  effective_to TEXT,
  source TEXT,                            -- file/commit where it lives
  notes TEXT,
  UNIQUE (component, version)
);

CREATE TABLE experiment (
  id INTEGER PRIMARY KEY,
  code TEXT NOT NULL UNIQUE,              -- 'EXP-001'
  title TEXT NOT NULL,
  problem TEXT NOT NULL,
  stage TEXT NOT NULL,                    -- 'video','lipsync','tts','reference','edit','render','orchestration'
  hypothesis TEXT NOT NULL,
  proposed_change TEXT NOT NULL,
  baseline_json TEXT,                     -- metrics snapshot (from report.py) before the change
  baseline_scope TEXT,                    -- which units/shots/attempts the baseline covers
  config_before INTEGER REFERENCES config_version(id),
  config_after INTEGER REFERENCES config_version(id),
  test_scope TEXT,                        -- where it is tried (units / shot types)
  implemented_on TEXT,
  results_json TEXT,                      -- metrics snapshot after
  quality_eval TEXT,                      -- owner's / visual evaluation, verbatim where it is the owner's
  cost_delta TEXT,                        -- per resource, measured (never estimated as a result)
  time_delta TEXT,
  status TEXT NOT NULL DEFAULT 'PROPOSED' CHECK (status IN
     ('PROPOSED','APPROVED','TESTING','ACCEPTED','REJECTED','REVERTED')),
  outcome TEXT CHECK (outcome IN ('demonstrated_improvement','no_measurable_improvement','regression',
                                  'insufficient_evidence') OR outcome IS NULL),
  approved_statement TEXT,                -- owner's words (required for APPROVED and beyond)
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE experiment_event (
  id INTEGER PRIMARY KEY,
  experiment_id INTEGER NOT NULL REFERENCES experiment(id),
  at TEXT NOT NULL,
  status TEXT NOT NULL,
  note TEXT,
  by TEXT NOT NULL                        -- 'agent' | 'owner'
);

-- Production knowledge: every entry cites real records (attempt natural keys, files, experiments).
CREATE TABLE knowledge (
  id INTEGER PRIMARY KEY,
  code TEXT NOT NULL UNIQUE,              -- 'K-001'
  category TEXT NOT NULL CHECK (category IN
     ('technique','model_limitation','failure_pattern','prompting','reference_prep','lipsync','rendering',
      'rejected_experiment','lesson')),
  stage TEXT,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  evidence_json TEXT NOT NULL,            -- [{"kind":"attempt","key":"kling:..."}, {"kind":"file","path":...}, ...]
  confidence TEXT NOT NULL CHECK (confidence IN ('observed_once','repeated','measured','experiment')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','superseded','retracted')),
  created_at TEXT NOT NULL,
  source TEXT NOT NULL                    -- where it was written down first (memory file, ledger, report)
);

CREATE TABLE analysis_report (
  id INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  scope TEXT NOT NULL,                    -- 's01e01' or 's01e01..s01e03'
  path TEXT NOT NULL UNIQUE,              -- markdown file under analytics/reports/
  metrics_json TEXT NOT NULL,             -- the exact numbers the report was generated from
  interpreted_by TEXT                     -- 'agent' when Claude added interpretation; NULL = numbers only
);
