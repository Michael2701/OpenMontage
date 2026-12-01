# FilmCrewCodex professional analytics in OpenMontage

One production analytics system: OpenMontage's existing analytics (`lib/prod_analytics`: attempts, charges, assets,
time) extended with FilmCrewCodex's professional evidence. FilmCrewCodex exposes portable telemetry and its own
records (TELEMETRY.md in the FilmCrewCodex repository); this package ingests them, correlates them with generation and cost, and
reports them. OpenMontage remains the authority for generation history and expenditure; no second ledger exists.

## 1. Data flow
```
FCC hooks ──► .fcc/telemetry/events.jsonl ─┐
FCC records (state, reviews, gate log, owner) ─┼─► sources/fcc.py ─► fcc_* tables ─┐
Claude Code transcripts ─► sources/claude.py ─► activity, claude_usage ─────────────┼─► report_fcc.py ─► /api/fcc ─► Professional page
provider ledgers, tool events ─► sources/pipeline.py ─► attempt, charge ───────────┘                └─► retro_fcc.py (retrospective)
```
`python -m lib.prod_analytics sync` runs every collector (`claude_usage` and `fcc` follow the existing ones); the Stop
hook already triggers a background sync. Projects ingested: the active series if it has `.fcc/`, or
`OPENMONTAGE_FCC_PROJECTS` (os.pathsep-separated roots).

## 2. Schema (migration 0006, additive)
`fcc_project`, `fcc_skill_version`, `fcc_event`, `fcc_ingest_issue`, `fcc_gate`, `fcc_review`, `fcc_finding`,
`fcc_defect`, `fcc_correction`, `fcc_correction_status`, `fcc_decision`, `fcc_intervention`, `claude_usage`.
No existing table changes. Correlation with OpenMontage records: the FCC unit id is read by the project's adapter
(`classify`, section 7): e.g. FCC unit `u01_p02/001.2` → unit `u01`, shot `001`, clip `001.2` (the same scheme as
attempts); unit schemes the adapter does not know stay FCC-only (no guessed mapping).

## 3. Ingestion rules
- **Incremental, idempotent.** Logs are read by byte offset (`ingest_state`). Only complete lines are read; a line
  still being written is read on the next sync. Events deduplicate by `event_id`, gate lines by content hash,
  reviews by (packet, record hash), decisions by id (or date+unit+text), corrections by id, model messages by id.
  A replay (offsets deleted) adds nothing.
- **Never silent.** Malformed JSON, unknown schema, missing fields and unreadable records become `fcc_ingest_issue`
  rows (shown on the page). A failing part (e.g. unreadable reviews) is rolled back alone and recorded; the other parts
  ingest, and the next sync recovers.
- **Privacy.** Only the documented event fields are stored (whitelist); free text longer than 400 characters is
  dropped. Prompt text, reasoning and secrets are never stored.
- **History.** Nothing is created for the time before FilmCrewCodex was installed (`fcc_project.installed_at`);
  historical attempts keep `historical=1` and appear only in the baseline.

## 4. Metric definitions
Every view returns its `basis`; a value that cannot be measured is `{"available": false, "why": …}`.

| Metric | Definition | Basis |
|---|---|---|
| Skill invocations | `skill.invoked` events + explicit workflow commands (`prompt.submitted` with an FCC skill) per skill, session, version (`skill_sha256`) | actual |
| Repeated invocation | invocations of the same skill in one session beyond the first | actual |
| Skill combinations | skill pairs invoked in the same session | actual |
| Required-skill coverage | per workflow execution with `requires_mode: all`: required skills invoked (not denied) in its window or loaded earlier in the session ÷ required. The window runs until the next workflow the current one does not require (a required sub-workflow such as fcc-wf-review counts inside it). Only **complete** executions enter the aggregate: closed by a later workflow, or the session has had no activity for an hour; open windows are reported as incomplete, never as misses. Requirements come from the library version the execution ran with; unknown library → unavailable | deterministic |
| Observable missed invocation | a required skill neither in the window nor earlier in the session | deterministic |
| Not-required invoked | skills invoked in the window that the workflow does not list (not called "unnecessary": no ground truth) | actual |
| Routing after compaction | executions whose window contains a `session.started` with `start_source=compact` | actual |
| Per-stage workflows | produce-scene: the stage workflows invoked (stages not reached are not misses) | actual |
| Decisions | `decisions_applied` per unit/discipline; revisions = with `supersedes`; fully recorded = alternatives + evidence + rationale | recorded |
| Defect | review findings merged by item + rule (key: unit + first cited rule + first title words, else unit + dimension + title) plus corrections no finding explains (author/validator detection) | derived |
| Defect classification | F5 → subjective; F4 → recommendation (intentional if it says declared/intended); F1–F3: false_positive if a correction recorded "no defect"; **confirmed** only with validation evidence (a revalidated correction, or a later review of the unit that passes the finding's dimension and does not report it again); **acted_on** if a correction was closed without validation or a decision cites the finding in its grounds; unresolved if its corrections are open/failed/escalated; else suspected. Several corrections of one finding stay one defect (best outcome); the basis is carried from the correction | derived / inferred |
| Detected before paid generation | 1 if detected before the first **real** paid attempt of the plan (simulated attempts excluded; any OpenMontage clip name of the plan), 0 after; NULL when there is no paid attempt yet (reported as "no paid attempt yet", never as prevention) or the detection time is unknown. Author-found defects have no detection time in the records: their first observation is an upper bound that can only prove "before". Prevented spend is not estimated | derived |
| Correction outcome | revalidated → confirmed (recorded); a later passing review of the unit → confirmed (derived, the review is named); recorded resolution "no defect" → no_defect (a note starting with "No defect" → inferred); closed otherwise → unconfirmed; failed/escalated as recorded; else open. No free-text success heuristics. Corrections removed from the state are kept and flagged `removed` | recorded / derived |
| Confirmed rate | confirmed ÷ (closed outcomes except no_defect) | derived |
| First-attempt success | confirmed with `attempts = 1` ÷ confirmed with known attempts; unavailable when attempts are not recorded | recorded |
| Intervention | escalations (`open_questions`), signed owner records (`.fcc/owner/**` with signature; a multi-unit approval is one row with its units in `fcc_units`, migration 0007), recorded owner instructions | recorded |
| Intervention class | escalation with a reserved basis → required (reason from the basis); a question to a "director" or without a basis while FilmCrewCodex directs → **avoidable** (the Q1–Q5 pattern); signed owner records → required; instructions → unclassified unless the record classifies them | rule |
| Routine decisions resolved autonomously | decisions ÷ (decisions + avoidable escalations), **of recorded decision points only** | derived |
| Owner wait | `activity.owner_wait` in FilmCrewCodex sessions (gap between turns) | approximate |
| Review value | per review: verdict, findings by class, blocking findings later validated / acted on / false / unresolved; duration = `agent.requested` → `agent.stopped` (hook events), else the reviewer transcript's first-to-last message (approximate) — the Agent tool call itself returns at once for background reviewers; tokens = the reviewer's own transcript | recorded / actual |
| False-positive rate | false-positive blocking findings ÷ blocking findings, ground truth only from "no defect" corrections | derived |
| Gate metrics | FCC gate log decisions by category (financial authorization, owner acceptance, professional judgment, consent, configuration, technical validation), repeated denials only for the same unit and capability (denials without them are counted, not interpreted), denial followed by an allowed decision for the same unit/capability ("resumed") | recorded |
| Tokens | one row per model message id (`claude_usage`): input, cache read, cache write, output; main session and subagents separately; largest single-message context per session (context size) vs cumulative processed input; by Claude Code's `attributionSkill` | actual (attribution is not exclusive use) |
| Economics | per FCC unit: real attempts, accepted clips, credits with their basis, attempts without credit data (credits per accepted clip only when none is unknown), rejected credits; simulated (fake-provider) attempts shown apart and excluded from all totals | OpenMontage accounting |
| Baseline | video attempts per accepted clip, credits per accepted clip, rejected credits before vs since installation (install time from install.json, else the earliest FCC record, with its basis); simulated attempts excluded | comparison, not causation |
| Versions | each event belongs to the library of the latest session started before it (versions may alternate); decisions (date only) are attributed when that day ran one version, else counted as unattributed; defects without a detection time are left out | actual / derived |

**Token accounting rules.** A transcript repeats a message once per content block, and a resumed or forked session
repeats earlier messages: the message id counts it once. Subagent messages live in their own transcripts and are never
added to the parent session. Sessions without usage are listed (`sessions_without_usage`). API-equivalent cost is
reported only if Anthropic pricing rows exist in `pricing`, and then labelled an estimate, never an invoice
(subscription usage).

## 4a. Robustness
Each event, gate line and state record is ingested in its own savepoint: a bad record (malformed, non-scalar values,
unreadable time) becomes an ingest issue with its byte offset and the others continue. A replaced or truncated log
(different inode or first line) is read again from the start and recorded. FCC ingestion never creates OpenMontage
units or shots (lookup only). Events with an unknown schema major are skipped as issues; after upgrading the collector,
`python -m lib.prod_analytics sync --reingest fcc_events` reads them again (ids deduplicate).

## 5. Interfaces
- API: `GET /api/fcc` (all views), `GET /api/fcc/{view}` (`overview, skills, routing, workflows, decisions, defects,
  corrections, reviews, gates, autonomy, tokens, economics, versions`), `GET /api/fcc/retrospective`; `?project=<id>`.
- UI: navigation "FilmCrewCodex" → `/professional` (KPIs, skills, routing, workflows, defects, corrections, reviews,
  gates, autonomy, economics with baseline, tokens, versions, retrospective; unavailable measurements are shown with
  their reason).
- CLI: `python -m lib.prod_analytics fcc <view> [--project N]`; `fcc retrospective [--write]` (markdown, also stored in
  `analysis_report`).

## 6. Continuous improvement
Production → telemetry → analysis (`report_fcc`) → retrospective items with evidence and support label
(`evidence` / `speculative`) → improvement hypothesis → skill/workflow change in FilmCrewCodex (versioned, reviewed,
regression-tested; never during a scene) → new library version (`library_sha256`) → comparison on comparable work.
The retrospective lists recurring defect origins, unresolved findings, unsuccessful or unconfirmed corrections,
avoidable escalations, observable routing misses, review value, repeated gate denials, expensive failures, instrument
gaps and context size; it proposes, it does not change anything.

## 7. Limitations
Defect deduplication is conservative (different wording of the same item stays two defects). Author-detected defects
have no detection time in the records: the first observation by analytics is used (an upper bound). Workflow
completion and stage durations are not emitted. Incremental review detection is not measurable (author-side detection
times are not recorded). Decision discipline is known only when the decision lists its skills.

## 8. Activation and migration
1. Merge the branch; `python -m lib.prod_analytics sync` applies migration 0006 and backfills token usage from existing
   transcripts once (its own offsets).
2. FilmCrewCodex projects: re-run `fcc init` once to install the telemetry hooks and the skills manifest.
3. Rebuild the UI if needed: `cd lib/prod_analytics/web && npm run build` (the server builds a missing `dist`).
Rollback: the tables are additive; reverting the code leaves them unused.

## 7. Project adapter and project data (analytics is project-agnostic)

`lib/prod_analytics` knows only generic contracts: tool events, tool job ledgers, the ops / decisions / remediation
JSONL logs, asset registries, Claude transcripts, FCC records and the production-control store. How one project names
its units, shots and clips lives in the project, behind a small adapter named in `series.json`:

```json
"production_analytics": {"active": true, "title": "My film", "code": "my-film", "adapter": "analytics/adapter.py",
                         "faces": {"match_sim": 0.4}}
```
`adapter` is a plain Python file, path relative to the series folder, loaded with importlib from that file. All
functions are optional (a missing one falls back to the default adapter). Protocol (the docstring of
`lib/prod_analytics/adapter.py` is the reference):

| function | meaning |
|---|---|
| `classify(path_or_id) -> dict or None` | file path, tool shot id, FCC unit id or unit code → `{unit, unit_kind, shot, clip, component}`; optional extras `season`, `op_type` (kind of a still), `aliases` (other names of the same clip) |
| `unit_kinds() -> list[str]` | the unit kinds (validated in code; also the display order) |
| `ledgers() -> list[str]` | globs, relative to the series folder, of tool job ledgers in the `kling_jobs.json` format (`**/kling_jobs.json` is always read) |
| `collectors() -> list[callable(con)]` | project-only sources, run by `sync` as `adapter:<name>` |
| `pre_submit(tool, inputs) -> list[{code, severity HIGH/MEDIUM/LOW, message}]` | checks before a paid call; HIGH refuses (`kling_cli_video`) |

The default adapter has one unit per project (unit = the project code, kind `project`), no shots, no collectors, no
checks. `preflight` rules are an adapter attribute `PREFLIGHT_RULES` (the engine is `preflight.py`).

**Data lives in the project or in signed records, never in code.**
- Knowledge: `<series>/analytics/knowledge.jsonl` (`{"type": "knowledge" | "config", ...}`) and
  `<series>/analytics/remediations.jsonl`.
- Budgets: ONLY the owner-signed delegations of the project (`.fcc/owner/delegations`, verified like production
  control does). Spend: the production-control store `.fcc/instrument/control.db` (`reservations.consumed`). The
  `control` collector copies both into `delegation_budget` / `control_reservation`; `budget.check` and the dashboard
  read them. A project without `.fcc` has no budgets (its spend is still counted).
- Prices and subscriptions: `production_settings.yaml` `pricing:` and `subscriptions:`. Dashboard language:
  `analytics.locale` (`en` default, `ru`).

Environment: `OM_ANALYTICS_SERIES_DIR`, `OM_ANALYTICS_DB`, `OM_ANALYTICS_OPS` (the old `LEGACY_*` names still work for
one release, with a DeprecationWarning). Migration `0008_agnostic.sql` drops the `unit.kind` and `charge.resource`
CHECK lists (free text; existing rows stay) and adds the two control tables. The season-1 legacy readers
(scene pack, animatic, COST_LEDGER, manifest plans, fal ledger, season-1 QC gates) were removed; git history keeps them.

Notes: provenance sidecars (`*.png.json`) are read from the whole series folder (hidden and cache folders excluded), so
generations outside the old `episodes`/`segments`/`shared` layout are counted; a copy of the same generation in another
folder (same created_at, seed and prompt) is counted once. A series configuration in error (two active series, broken
`series.json`) or an unreadable control store fails closed: project checks and budgets refuse instead of being skipped.
An uncontrolled paid Kling call in a series with `.fcc/project.json` is refused (its spend would never reach the signed
budget). `sync --only` rejects unknown collector names.
