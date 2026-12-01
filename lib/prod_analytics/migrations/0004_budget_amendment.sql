-- Owner-approved changes to an approved budget (raise or lower). The original approval row in `budget` is never
-- edited: the effective limit = budget.limit_amount + SUM(delta) of its amendments. Owner's words are verbatim.
CREATE TABLE budget_amendment (
  id INTEGER PRIMARY KEY,
  scope_type TEXT NOT NULL,
  scope_code TEXT NOT NULL,
  resource TEXT NOT NULL,
  component TEXT NOT NULL DEFAULT '',
  delta REAL NOT NULL,
  approved_on TEXT NOT NULL,
  approved_statement TEXT NOT NULL,
  source TEXT,
  UNIQUE (scope_type, scope_code, resource, component, approved_on, delta)
);
