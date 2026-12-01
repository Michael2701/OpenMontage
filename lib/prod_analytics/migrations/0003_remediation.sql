-- How each rejection / failure was handled.
-- One row per remedial action. A problem can have several actions (first one failed, second solved it).
CREATE TABLE remediation (
  id INTEGER PRIMARY KEY,
  natural_key TEXT NOT NULL UNIQUE,
  problem_attempts TEXT NOT NULL,          -- JSON list of attempt natural keys that showed the problem
  problem TEXT NOT NULL,                   -- short statement of the defect
  action TEXT NOT NULL,                    -- what was done about it (technique, prompt change, re-stage, post fix, …)
  action_kind TEXT NOT NULL CHECK (action_kind IN
     ('retry_same','prompt_change','reframe','new_frame','post_fix','split_shot','retime_audio','trim',
      'canon_fix','skip','owner_decision','other')),
  result_attempts TEXT,                    -- JSON list of attempt natural keys produced by the action
  outcome TEXT NOT NULL CHECK (outcome IN ('solved','partly','failed','pending')),
  cost_note TEXT,                          -- measured cost of the action (credits/USD/time), from the records
  knowledge_code TEXT,                     -- K-xxx if the lesson was generalised
  at TEXT NOT NULL,
  source TEXT NOT NULL                     -- 'remediations.jsonl' | 'seed'
);
