# OpenMontage + FilmCrewCodex

This fork adds what [FilmCrewCodex](https://github.com/Michael2701/FilmCrewCodex) (FCC) needs from an execution
layer. FCC holds the film crew's professional knowledge and gates as Claude Code skills; OpenMontage does the work.

The rule: **FCC decides what must be true; OpenMontage runs the tool, holds the provider keys, and refuses paid work
the owner has not authorised.**

Standalone OpenMontage use is unchanged. Everything below applies only to **controlled projects**, which are folders
with `.fcc/project.json` created by `fcc init`.

## What this fork adds

| Area | Where | What it does | Read more |
|---|---|---|---|
| Production control | `lib/production_control/`, `tools/base_tool.py` | Every paid tool call checks the owner's signed authority, budget, retry limit and locked inputs before it runs, and settles the real charge afterwards. Optional broker mode keeps the keys under a separate OS user | [PRODUCTION_CONTROL.md](PRODUCTION_CONTROL.md) |
| Scriptable tool runner | `tools/run.py` | `python -m tools.run TOOL --inputs request.json --unit UNIT [--dry-run]`: one JSON result on stdout. This is the command FCC bindings call (`bin/om` in a project) | `python -m tools.run --list` |
| Production analytics | `lib/prod_analytics/` | Ledger of attempts, charges, picks and rejections; FCC telemetry ingestion; dashboard | [FCC_ANALYTICS.md](FCC_ANALYTICS.md) |
| Provider tools | `tools/audio/elevenlabs_sfx.py`, `tools/audio/elevenlabs_voice_design.py`, `tools/video/kling_cli_video.py`, `tools/analysis/typesafe_jev.py` and others | Paid tools written for controlled production: provider-reported charges, "not submitted" signalling so refused calls are not billed | [PROVIDERS.md](PROVIDERS.md) |
| Settings | `production_settings.yaml`, `lib/production_settings.py` | Machine paths and tool settings in one file. Includes verified Kling prices, used when the provider reports no charge | the file itself |

## Using it with FilmCrewCodex
1. Install FCC and run `fcc init` in your film project ([FCC INSTALL](https://github.com/Michael2701/FilmCrewCodex/blob/main/docs/INSTALL.md)).
2. Put provider keys in this repository's `.env` (see `.env.example`). Never put them in the film project.
3. In the project, add a `bin/om` wrapper:
   ```bash
   exec env PYTHONPATH=<OpenMontage> <OpenMontage>/.venv/bin/python -m tools.run "$@"
   ```
   Then bind FCC capabilities to it in `.fcc/bindings.json`. FCC's [INTEGRATION](https://github.com/Michael2701/FilmCrewCodex/blob/main/docs/INTEGRATION.md) explains bindings, and FCC's
   [JEV](https://github.com/Michael2701/FilmCrewCodex/blob/main/docs/JEV.md) has a complete example for `analysis.external`.
4. The owner signs a config approval and a delegation with budgets (`fcc owner …`). Paid calls without them are
   refused with a `G-…` gate reason, and nothing is charged.

## Provenance
This branch is one commit on top of upstream OpenMontage. It contains the integration work of a private production
fork; production data (budgets, knowledge entries, the production's names) is not published, and the code that
reads that data is. License: AGPL-3.0, as upstream.
