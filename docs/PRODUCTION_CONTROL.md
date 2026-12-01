# Production control: owner authority, budgets and input integrity for paid operations

`lib/production_control/` makes OpenMontage the final execution authority for paid (provider-billed) operations in
**controlled projects** — film projects whose owner delegates production to an agent (FilmCrewCodex). Standalone
OpenMontage use is unchanged.

## 1. Where it is enforced

`BaseTool.__init_subclass__` wraps every concrete `execute()`:
`asset cache → production control → Backlot instrumentation → tool`. Every route that runs a tool's `execute` passes
the control wrapper: the registry, selectors (their nested provider call), project CLIs such as the series `bin/r2`,
scripts, `python -c`, subclasses and wrappers. A cache hit spends nothing and is not checked.

Billing class (`BaseTool.billing`): `paid`, `free`, or `delegating` (selectors). Unset → `runtime=API|HYBRID` count
as paid (fail closed), local runtimes as free. `python -m lib.production_control classify` lists every tool.

## 2. Modes

| Mode | When | Integrity |
|---|---|---|
| standalone | no machine policy and no `.fcc/` around the call | — (unchanged behaviour) |
| controlled / in-process | a `.fcc/` directory is an ancestor of an input path or the cwd, or `OPENMONTAGE_CONTROLLED_PROJECT` names one | guard runs in the caller's process, as the caller's OS user: **tamper-evident only** |
| controlled / broker | root-owned `/etc/openmontage/production-control.json` names a broker socket | the broker runs as its own OS user and alone holds provider credentials and the authoritative store |

Control can be switched on by the environment but never off. A root machine policy makes every paid call on the
machine controlled; a paid call that cannot be attributed to a controlled project is refused.

## 3. Checks (all fail closed)

1. Project and configuration load (`.fcc/project.json`, `.fcc/bindings.json`); a `.fcc/` without a readable
   project file refuses.
2. Trust anchor: OpenSSH `allowed_signers`; strict policy requires a root-owned, non-writable file
   (`/etc/filmcrewcodex/allowed_signers`). Test anchors only with `OPENMONTAGE_CONTROL_INSECURE_TEST=1` in
   in-process mode, reported in every decision.
3. Owner-approved configuration: the newest signed `config` approval must hash-match both configuration files.
4. Unit: `inputs["production"]["unit"]`, or an instrument `unit_rule` (e.g. the series `s01e01-seg02-006.1A` →
   `s01e01_seg02/006.1A`).
5. Operation and binding: the tool's operation (`instrument.tools`, the tool's `control_operation`, or the default
   table by `capability`) must have a `paid` binding with a cost model.
6. Authority: the **newest** signed delegation covering (unit, operation) decides — if it is expired, revoked or
   superseded the call is refused; there is no fallback to an older, broader record. Valid records are remembered
   in the control store; deleting a revocation or a newer delegation changes nothing once seen.
7. Inputs: every local file the call consumes must lie inside the project (G-INPUT; outside files are never read,
   hashed or echoed) and is hashed; when the binding requires `reference_lock`, each must be in the governing signed
   approval (`reference_lock: owner`) or lock record (`delegated`, project-relative paths only) with the same sha256,
   every locked artifact must be unchanged, and remote/inline inputs (URLs, `data:`) are refused. The governing
   approval is the newest `reference_frame`/`inputs` approval covering the unit: `subject.unit` is the unit, or the
   multi-unit form `subject.units` lists it (FCC ADR-0031: one owner signature for a batch of units; every artifact
   carries `unit`, every listed unit has one; `subject.unit` must then be absent, and unit names are exact, without
   `*?[`). The newest decides: if it is revoked or expired the call is refused, never an older approval, and two at the
   same instant are ambiguous. A multi-unit approval locks each unit with only its own tagged
   artifacts, so a changed file makes only its unit stale; `identities` apply record-wide.
   Estimates use the values the tool will actually send (`control_cost_basis`); a paid estimate of 0 is refused.
8. Review (`require_review` delegations): a captured independent review PASS for the unit's current locked bytes.
9. Consent: declared identities need signed consent covering the operation.
10. Idempotency: a completed operation key is never executed again; an unknown/reserved one is never retried
    automatically. Resume (poll/download only, never a new submission) is allowed only when the instrument's own store
    holds the provider job id, noted by the tool at submission (`note_provider_job`); tool ledgers the caller can
    write are not evidence. A caller may assert `production.authority` but it must equal the newest covering record.
11. Retry limit per (authority, unit, operation); budget per (authority, resource[, operations]).

## 4. Accounting (`store.py`)

Ordering of records uses issued_at as a time; two records issued at the same instant are ambiguous and refused.
Reservation states: `reserved` → `completed` (actual cost when reported, else estimate) | `failed` (estimate kept) |
`released` (the tool reported `provider_submitted: false`, or a signed owner `reconciliation` approval lists it) |
`unknown` (exception or crash). Check-and-reserve is one `BEGIN IMMEDIATE` transaction. The caller can only consume
budget: `reconcile` turns unknown into charged; `release` needs the owner's signature. Estimates: the owner-approved
binding sets the floor; `raise_from` inputs can only raise it. Every settled operation is emitted to
`lib/prod_analytics` (`ops.jsonl`) for measurement; analytics are never consulted for authorization.

## 5. Kling (`kling_cli_video`) in controlled projects

`analytics_check: false` and a video submission without `retry_policy` are refused; a missing estimate is refused;
`shot_plan` "owner words" (agent-writable) are replaced by signed approvals/locks (G-LOCK); the
analytics budget check is replaced by the signed delegation budget; the adapter's pre_submit technical checks still apply and fails closed. Standalone
behaviour is unchanged.

## 6. Broker

`python -m lib.production_control serve --socket S --state DIR --outbox DIR --anchor A`, installed by the owner with
`scripts/production_control/install_broker.sh` (root): dedicated user `om-broker`, root-owned snapshot of the
committed tree and virtualenv, credentials readable only by `om-broker`, root-owned machine policy, systemd unit. The
broker refuses to start if its code, interpreter, state directory or anchor are writable by another user. Clients
send `{tool, inputs, production}`; the broker refuses inputs outside the attributed project, stages project files
content-addressed (`staged/<sha256>/<name>`: the hashed bytes are the bytes sent, and job keys stay stable), keeps
one authoritative tool ledger per (project, tool), runs the guard on its own store, executes, and returns results
plus every artifact through the outbox (files 0644 under the unit's UMask 0077). Installation runs git as the
invoking owner, never as root; install a reviewed commit (`--ref`).

## 7. Threat model

| Actor / route | Controlled? |
|---|---|
| Agent calls a paid tool through any OpenMontage code path | yes (both controlled modes) |
| Agent edits project config, cost estimates, delegation files, locks after approval | yes — refused |
| Agent signs records with its own key, forges approvals or reconciliation | yes — unknown signer (in-process mode without a root machine policy: an agent that sets the INSECURE_TEST variables can install its own test anchor; a root policy or the broker ignores them) |
| Agent deletes revocations / newer delegations | yes once the store has seen them (broker: protected; in-process: tamper-evident) |
| Agent deletes or recreates the control store or budget ledger | broker: yes; in-process: **no** (store identity changes; detectable only) |
| Agent deletes the whole `.fcc/` | broker/machine policy: yes (unattributed call refused); in-process without policy: **no** |
| Agent edits OpenMontage code or writes its own provider client | broker with credentials moved: yes (no credentials); in-process: **no** |
| Agent reads provider credentials and calls a provider directly (`kling` CLI, curl, skill scripts, `fal_client`) | only when credentials are removed from the agent's account (broker install step) |
| Agent forges a review record | **no** — review records are produced in the agent's session; G-REVIEW is a process control |
| A user with root / passwordless sudo, or with the owner's private key | **no** (out of scope; `doctor` reports passwordless sudo as a blocker) |

## 8. Operations

`python -m lib.production_control status|doctor|classify|reconcile|release|serve` — see `--help`.
`python -m lib.asset_registry verify|backfill REGISTRY --season N` — content verification of the asset registry.
