-- Controlled regeneration and prompt evaluation.
-- What an attempt was made of and why the next one was made: the generation mode, the prompt's hash and version, the
-- inputs' fingerprint (file hashes by variable), the variables really changed against the shot's previous attempt,
-- and the failure of this attempt as the retry that followed it recorded it — the observation kept apart from the
-- cause hypothesis.
ALTER TABLE attempt ADD COLUMN mode TEXT;                 -- command (image_to_video, omni_ref_video, …)
ALTER TABLE attempt ADD COLUMN prompt_sha TEXT;           -- sha256[:16] of the submitted prompt
ALTER TABLE attempt ADD COLUMN prompt_version TEXT;       -- the spec's version tag
ALTER TABLE attempt ADD COLUMN inputs_fingerprint TEXT;   -- JSON {prompt, start_frame, references, model, arguments}
ALTER TABLE attempt ADD COLUMN changes_json TEXT;         -- JSON {changed: [variables], one_variable} vs the previous attempt
ALTER TABLE attempt ADD COLUMN failure_code TEXT;         -- the cause class (the project's failure-code taxonomy)
ALTER TABLE attempt ADD COLUMN failure_observed TEXT;     -- what was seen
ALTER TABLE attempt ADD COLUMN failure_hypothesis TEXT;   -- what may have caused it (not a fact)
ALTER TABLE decision ADD COLUMN failure_code TEXT;
ALTER TABLE decision ADD COLUMN hypothesis TEXT;
