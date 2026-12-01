---
name: kling-cli
description: How OpenMontage generates with Kling — always through the `kling_cli_video` tool (official Kling CLI on the owner's subscription), never by calling the CLI or the Kling API directly. Covers the budget gate, the jobs ledger, frame approval and the production rules.
---

# Kling via `kling_cli_video`

`kling_cli_video` (tools/video/kling_cli_video.py) wraps the **official Kling CLI** (`npm i -g @klingai/cli-global`,
`kling login`; binary set in `production_settings.yaml` → `kling.cli`). The CLI's own usage guide is the official
`kling-cli` skill installed with it (Claude Code: `~/.claude/skills/kling-cli/`); read it for commands, models and
parameters (`who_am_i` declares the current model specs).

## Rules the tool enforces — do not work around them

- **Budget gate.** Before every submit the tool checks the unit's budget: the owner-signed delegation of the
  project (`lib/prod_analytics` `budget`, spend from the production-control store). No signed budget → the job is
  refused. Budgets exist only as signed delegations.
- **Jobs ledger.** Every job is written to the ledger (`jobs_ledger` input) *before* polling, so a paid generation is
  never resubmitted after a crash; re-running resumes polling.
- **Project checks.** The project's analytics adapter (`pre_submit`) may refuse a submit (e.g. frame approval, known
  weak spots); a HIGH finding must be designed out before paying.

## Production rules

- 720p clips; Super Scale in DaVinci Resolve. Model chosen per shot with a recorded reason; 2.5 Turbo primary, 4.0
  only for a named limitation of 2.5.
- Only the series' own recorded voices: Kling's audio is discarded and our take is laid on the lips; no LatentSync.
- No masks, plates or pasted heads/props in frames or clips; frames are whole generations.
- Prompts are concrete and positive (one photograph / camera → action → performance → lines → sound), no lists of
  prohibitions.
- Max 2 retries per shot, then stop and ask the owner.
