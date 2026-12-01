"""Kling video generation through the official Kling CLI (subscription credits).

The only channel is the official ``kling`` CLI (``npm i -g @klingai/cli-global``,
``kling login`` = browser OAuth). This tool never calls Kling HTTP endpoints,
never reads ``~/.kling/.credentials`` and never uses the separately billed Kling
API or fal.ai. It shells out to ``kling <command> --model M ...`` and
``kling query_tasks``, then downloads the finished file from the URL the CLI
returns.

Credit safety (every submission spends subscription credits):

* Each job is written to a **jobs ledger** (JSON) *before* polling, keyed by a
  hash of command + model + prompt + inputs + arguments. Running the same job
  again resumes polling of the stored ``generationId`` instead of submitting a
  second paid generation.
* A deliberate new attempt needs a new ``attempt`` number. With a ``retry_policy`` a later attempt of a
  shot also needs a ``retry`` record: the failure code of the attempt before (from the policy's taxonomy), what was
  observed and the cause hypothesis kept apart, and the input variables changed. The tool compares the declared
  changes with the real difference to the previous attempt in the ledger (prompt, start frame, references, model,
  arguments): an unchanged retry is allowed only for a stochastic failure, a recoverable grade problem is never a
  reason to regenerate, and beyond ``max_attempts`` the owner's words are needed (e.g. the first + 2 retries).
  In a controlled project (lib/production_control) that local cap and its ``owner_decision`` escape do not apply:
  the signed delegation's ``retry_limit`` (gate G-RETRY) is the only attempt limit, and text in the inputs never
  extends it.
  Every job records the prompt hash and version, the input files' hashes and the changes it made.
* Failed / timed-out jobs are recorded and never resubmitted automatically.
* ``creditsConsumed`` from the submit response is stored as reported. Credits
  are not converted to dollars (different billing). A completed job is settled at
  ``credits_charged`` with ``credits_basis``: ``provider`` (creditsConsumed from the
  submit or the ``query_tasks`` response) or ``price-table`` (the provider reported
  nothing: the verified price in ``production_settings.yaml`` ``kling.prices``).

Models, argument names and allowed values come from ``kling who_am_i``; this
tool passes them through unchanged and lets the server validate them (invalid
parameters are rejected before any charge).

Image commands (``image_to_image`` / ``text_to_image``, e.g. Kling Image O3 for
storyboard frames) go through the same ledger; every returned image is saved as
``<output stem>_<n><suffix>`` (``files`` in the job).

Pre-submit estimate: ``credits_per_second`` (verified price) or, for a model whose
price is not verified yet, ``max_credits_estimate`` — an explicit upper bound,
recorded as an estimate; the actual ``creditsConsumed`` is what gets recorded.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    RetryPolicy,
    ToolResult,
    ToolRuntime,
    ToolStability,
    ToolStatus,
    ToolTier,
)

SKILL_FLAGS = ["--skill-name", "kling-cli", "--skill-version", "0.2.3"]
DONE = {"completed", "partial_completed", "succeed", "success"}
FAILED = {"failed", "cancelled", "canceled", "error"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _run_cli(args: list[str], timeout: int) -> dict[str, Any]:
    from lib import production_settings
    cli = str(production_settings.get("kling.cli"))  # env KLING_CLI > production_settings.yaml kling.cli
    proc = subprocess.run([cli, *args, "-q", *SKILL_FLAGS], capture_output=True, text=True,
                          timeout=timeout)
    out = proc.stdout.strip()
    try:
        data = json.loads(out.splitlines()[-1]) if out else {}
    except json.JSONDecodeError:
        data = {}
    data.setdefault("ok", proc.returncode == 0 and bool(data))
    data["_returncode"] = proc.returncode
    if proc.returncode != 0 or not data.get("ok"):
        data["_stderr"] = proc.stderr.strip()[-2000:]
        data["_stdout"] = out[-2000:]
    return data


def _credits(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def _controlled() -> bool:
    try:
        from lib.production_control import is_controlled
    except Exception:
        return False
    return is_controlled()


def _download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=300) as r, open(tmp, "wb") as fh:
        shutil.copyfileobj(r, fh)
    tmp.replace(dest)


class KlingCLIVideo(BaseTool):
    name = "kling_cli_video"
    version = "0.1.0"
    tier = ToolTier.GENERATE
    capability = "video_generation"
    provider = "kling"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.STOCHASTIC
    runtime = ToolRuntime.API
    dependencies = ["cmd:kling"]
    install_instructions = ("npm i -g @klingai/cli-global --registry=https://registry.npmjs.org; "
                            "then `kling login` (browser OAuth). Region: kling.ai (global).")
    agent_skills = ["kling-cli"]
    capabilities = ["image_to_video", "text_to_video", "reference_to_video"]
    supports = {"reference_images": True, "elements": True, "native_audio": True,
                "subscription_credits": True}
    best_for = ["shots from approved reference stills, billed in Kling subscription credits"]
    not_good_for = ["speculative batches (every submission is charged)"]
    resource_profile = ResourceProfile(cpu_cores=1, ram_mb=256, vram_mb=0, disk_mb=500,
                                       network_required=True)
    retry_policy = RetryPolicy(max_retries=0)
    control_analytics = False   # its jobs ledger is collected by lib/prod_analytics (no second analytics record)
    side_effects = ["spends Kling subscription credits", "uploads local reference files to Kling",
                    "writes the video, a <output>.json sidecar and the jobs ledger"]
    user_visible_verification = ["Watch the clip: identity, costume, set, motion, no extra people"]

    input_schema = {
        "type": "object",
        "required": ["command", "model", "prompt", "output_path", "jobs_ledger", "shot_id"],
        "properties": {
            "command": {"type": "string", "enum": ["image_to_video", "omni_ref_video", "text_to_video",
                                                   "image_to_image", "text_to_image"]},
            "model": {"type": "string", "description": "exact model name from `kling who_am_i`"},
            "prompt": {"type": "string"},
            "images": {"type": "array", "items": {"type": "string"},
                       "description": "--image values (local path or URL), in declared slot order"},
            "tail_image": {"type": "string"},
            "inputs": {"type": "object", "additionalProperties": {"type": "string"},
                       "description": "named slots: --input name=path (not combined with images)"},
            "arguments": {"type": "object", "description": "declared model arguments, e.g. duration, resolution, enable_audio"},
            "elements": {"type": "array", "description": "[{id, bindName, type}] for --elements"},
            "shot_id": {"type": "string"},
            "attempt": {"type": "integer", "minimum": 1, "default": 1},
            "output_path": {"type": "string"},
            "jobs_ledger": {"type": "string"},
            "poll_seconds": {"type": "integer", "minimum": 0, "maximum": 3600, "default": 900},
            "rationale": {"type": "string"},
            "credit_cap": {"type": "number", "minimum": 0,
                           "description": "hard ceiling for this ledger (episode): refuse to submit if spent + estimate would exceed it"},
            "credits_per_second": {"type": "number", "minimum": 0,
                                   "description": "verified price used for the pre-submit estimate (e.g. 3 for 2.5 Turbo 720p)"},
            "max_credits_estimate": {"type": "number", "minimum": 0,
                                     "description": "upper-bound estimate of the whole job when the price is NOT verified "
                                                    "(calibration); used instead of credits_per_second"},
            "preflight_ack": {"type": "object", "additionalProperties": {"type": "string"},
                              "description": "project preflight: {risk code: how the weak spot was designed out} "
                                             "(read by the project adapter's pre_submit)"},
            "preflight_lines": {"type": "array", "description": "dialogue lines [[id, t], ...] of the clip, for the project preflight"},
            "shot_plan": {"type": "string", "description": "path of the project's shot plan, for the project adapter's pre_submit "
                                                            "(e.g. a frame-approval gate)"},
            "clip": {"type": "string", "description": "shot/clip id inside the project's plan, for the adapter's pre_submit"},
            "prompt_version": {"type": "string", "description": "the spec's prompt version (analytics)"},
            "retry_policy": {"type": "object", "description": "controlled regeneration: {max_attempts, failure_codes, "
                                                              "variables, no_retry_codes}; enforced when given"},
            "retry": {"type": "object", "description": "a later attempt: {failure_code, observed, hypothesis, changed: "
                                                       "[variables], owner_decision}"},
            "analytics_check": {"type": "boolean", "default": True,
                                "description": "check the unit's signed delegation budget (lib/prod_analytics) and the project "
                                               "adapter's pre_submit findings before submit. False only for work outside "
                                               "any controlled project."},
        },
    }

    def __init__(self, runner: Callable[[list[str], int], dict[str, Any]] | None = None,
                 downloader: Callable[[str, Path], None] | None = None) -> None:
        super().__init__()
        self._run = runner or _run_cli
        self._download = downloader or _download

    def get_status(self) -> ToolStatus:
        return ToolStatus.AVAILABLE if shutil.which("kling") else ToolStatus.UNAVAILABLE

    def estimate_cost(self, inputs: dict[str, Any]) -> float | None:
        return None  # subscription credits, reported per job as creditsConsumed

    # -- production control (lib/production_control) -------------------------
    @staticmethod
    def control_operation(inputs: dict[str, Any]) -> str:
        return ("generation.image.submit" if inputs.get("command") in ("image_to_image", "text_to_image")
                else "generation.video.submit")

    control_resume_supported = True   # a submitted job (id noted in the control store) is resumed by polling only

    @staticmethod
    def control_cost_basis(inputs: dict[str, Any]) -> dict[str, float]:
        """The cost-relevant values exactly as they will be sent to the CLI (arguments.*), for the estimate."""
        args = inputs.get("arguments") or {}
        out: dict[str, float] = {}
        for k, default in (("duration", 5.0), ("imageCount", 1.0)):
            try:
                out[k] = float(args.get(k, default))
            except (TypeError, ValueError):
                out[k] = float("nan")   # unparseable → no finite estimate → refused
        return out

    def control_actual_charge(self, result: ToolResult, resource: str) -> float | None:
        if resource not in ("kling_credits", "credits"):   # Kling reports subscription credits only
            return None
        data = result.data or {}
        job = data.get("job") or {}
        for v in (data.get("credits_charged"), job.get("credits_charged"), data.get("credits_consumed"),
                  job.get("creditsConsumed")):
            if _credits(v) is not None:
                return _credits(v)
        return None

    def control_actual_basis(self, result: ToolResult, resource: str) -> str | None:
        """Where the settled amount comes from: 'provider' (Kling reported it) or 'price-table' (verified price)."""
        data = result.data or {}
        return data.get("credits_basis") or (data.get("job") or {}).get("credits_basis") or \
            ("provider" if self.control_actual_charge(result, resource) is not None else None)

    @staticmethod
    def price_table_charge(inp: dict[str, Any]) -> tuple[float, str] | None:
        """(credits, which entry) from the verified price table ``kling.prices`` for this model and arguments, or
        None when no entry matches. Entries: {model, when: {argument: value}, per: image|second|job, credits, source}."""
        try:
            from lib import production_settings
            table = production_settings.get("kling.prices") or []
        except Exception:
            return None
        raw = inp.get("arguments") or {}
        args = {k: str(v).strip().lower() for k, v in raw.items()}
        for e in table if isinstance(table, list) else []:
            if not isinstance(e, dict) or e.get("model") != inp.get("model"):
                continue
            when = e.get("when") or {}
            if any(args.get(k) != str(v).strip().lower() for k, v in when.items()):
                continue
            try:
                rate = float(e["credits"])
                units = {"image": lambda: float(raw.get("imageCount", 1)),
                         "second": lambda: float(raw.get("duration", 5)), "job": lambda: 1.0}[e.get("per")]()
            except (KeyError, TypeError, ValueError):
                continue
            return rate * units, f"{e['model']} {json.dumps(when, sort_keys=True)}: {rate:g}/{e['per']}" \
                                 + (f" ({e['source']})" if e.get("source") else "")
        return None

    @classmethod
    def _settle_credits(cls, job: dict[str, Any], body: dict[str, Any], inp: dict[str, Any]) -> None:
        """Set credits_charged + credits_basis on a completed job: the provider's number when it gave one (submit or
        query_tasks response), else the price table; neither → left unset (the estimate stays the booking)."""
        if _credits(job.get("creditsConsumed")) is None:
            polled = body.get("creditsConsumed", body.get("credits_consumed"))
            if _credits(polled) is not None:
                job["creditsConsumed"] = polled
                job["credits_source"] = "query_tasks"
        if _credits(job.get("creditsConsumed")) is not None:
            job.update(credits_charged=_credits(job["creditsConsumed"]), credits_basis="provider")
            return
        priced = cls.price_table_charge(inp)
        if priced is not None:
            job.update(credits_charged=priced[0], credits_basis="price-table", credits_price=priced[1])

    @staticmethod
    def _controlled_refusal(inputs: dict[str, Any]) -> str | None:
        """OM-2: in a controlled project every mandatory production fact must be present; nothing is inferred from
        missing data and no opt-out applies."""
        try:
            from lib.production_control import is_controlled
        except Exception:
            return "production control unavailable; not submitted"
        if not is_controlled():
            return None
        if inputs.get("analytics_check") is False:
            return "controlled project: analytics_check=false is not allowed; not submitted"
        video = inputs["command"] not in ("image_to_image", "text_to_image")
        if video and not inputs.get("retry_policy"):
            return "controlled project: a video submission needs retry_policy; not submitted"
        if KlingCLIVideo._estimate(inputs) is None:
            return "controlled project: credits_per_second or max_credits_estimate is required; not submitted"
        return None

    # -- ledger ---------------------------------------------------------------
    @staticmethod
    def job_key(inp: dict[str, Any]) -> str:
        spec = {k: inp.get(k) for k in ("command", "model", "prompt", "images", "tail_image", "inputs",
                                        "arguments", "elements", "shot_id")}
        spec["attempt"] = inp.get("attempt", 1)
        return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        return json.loads(path.read_text()) if path.exists() else {"version": "1.0", "jobs": {}}

    @staticmethod
    def _save(path: Path, data: dict[str, Any], keys: list[str] | None = None) -> None:
        """Merge this process's jobs into the on-disk ledger under an exclusive lock (read-modify-write).

        Several submitters may share one ledger; re-reading under the lock means one
        process never drops jobs another process recorded meanwhile. With ``keys`` only
        those jobs are written: the rest of ``data`` may be a stale copy (loaded before a
        15-minute poll) and must not overwrite what other processes recorded since
        (lost updates: 006.4 a5 / 007.2 a4 stayed "submitted" while downloaded).
        """
        import fcntl
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            disk = json.loads(path.read_text()) if path.exists() else {"version": "1.0", "jobs": {}}
            mine = data.get("jobs", {})
            disk.setdefault("jobs", {}).update(mine if keys is None else {k: mine[k] for k in keys if k in mine})
            data["jobs"] = disk["jobs"]
            tmp = path.with_suffix(f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(disk, indent=2, ensure_ascii=False) + "\n")
            tmp.replace(path)

    def _submit_args(self, inp: dict[str, Any]) -> list[str]:
        a = [inp["command"], "--model", inp["model"]]
        for img in inp.get("images") or []:
            a += ["--image", img]
        if inp.get("tail_image"):
            a += ["--tailImage", inp["tail_image"]]
        for slot, src in (inp.get("inputs") or {}).items():
            a += ["--input", f"{slot}={src}"]
        for k, v in (inp.get("arguments") or {}).items():
            a += [f"--{k}", str(v)]
        if inp.get("elements"):
            a += ["--elements", json.dumps(inp["elements"])]
        if inp.get("rationale"):
            a += ["--rationale", inp["rationale"]]
        a += ["--prompt", inp["prompt"], "--poll=0"]
        return a

    @staticmethod
    def _estimate(inputs: dict[str, Any]) -> float | None:
        """Credits this submit may cost: verified per-second price × duration × count, or the declared upper bound."""
        if inputs.get("max_credits_estimate") is not None:
            return float(inputs["max_credits_estimate"])
        if not inputs.get("credits_per_second"):
            return None
        args = inputs.get("arguments") or {}
        secs = float(args.get("duration", 5))
        return secs * float(inputs["credits_per_second"]) * int(args.get("imageCount", 1))

    # -- main -----------------------------------------------------------------
    @staticmethod
    def _preflight_check(inputs: dict[str, Any]) -> str | None:
        """The project's own pre-submit checks (its adapter's ``pre_submit``, lib/prod_analytics/adapter.py). A HIGH
        finding refuses the submit; an adapter that fails or raises refuses it too (fail closed). With no adapter
        there are no project checks; in a controlled project production control stays the authority."""
        if inputs.get("analytics_check") is False:
            return None
        try:
            from lib.prod_analytics import adapter, series_root
            if series_root.CONFIG_ERROR is not None:
                return f"series configuration is in error ({series_root.CONFIG_ERROR}); project checks cannot run; not submitted"
            findings = adapter.pre_submit("kling_cli_video", dict(inputs))
        except Exception as exc:  # noqa: BLE001
            return f"project pre-submit check failed ({type(exc).__name__}: {exc}); not submitted"
        high = [f for f in findings if f["severity"] == "HIGH"]
        if high:
            return "pre_submit: " + "; ".join(f"{f['code']} {f['message']}" for f in high) + "; not submitted"
        return None

    @staticmethod
    def _analytics_budget_check(inputs: dict[str, Any]) -> str | None:
        """Outside a controlled project: the unit's budget is a signed delegation (lib/prod_analytics ``budget``),
        counted against the production-control spend. Returns a refusal message, or None to proceed. The unit is the
        adapter's reading of the shot id; a shot id the adapter cannot attribute is not checked here.
        Opt out only with inputs['analytics_check'] = False."""
        if inputs.get("analytics_check") is False:
            return None
        from lib.production_control import is_controlled
        if is_controlled():
            # OM-4: in a controlled project the owner-signed delegation budget, reserved by production control
            # before this call, is the authoritative budget.
            return None
        try:
            from lib.prod_analytics import attrib, budget, db
            standalone = budget.standalone_refusal()
            if standalone:
                return f"budget: {standalone}; not submitted"
            unit = attrib.from_kling_shot_id(str(inputs.get("shot_id", ""))).unit
            if not unit:
                return None
            est = KlingCLIVideo._estimate(inputs)
            if est is None:
                return ("analytics budget check needs credits_per_second (verified price) or max_credits_estimate "
                        "(upper bound for an unverified price); not submitted")
            op = ("generation.image.submit" if inputs["command"] in ("image_to_image", "text_to_image")
                  else "generation.video.submit")
            ok, msg = budget.check(unit, "kling_credits", est, operation=op, con=db.connect())
            return None if ok else f"budget: {msg}; not submitted"
        except Exception as exc:  # a broken analytics DB must not silently allow spending
            return f"analytics budget check failed ({type(exc).__name__}: {exc}); not submitted"

    # -- controlled regeneration ----------------------------------------------
    @staticmethod
    def _sha(path: str | None) -> str | None:
        """A local file's sha256; a URL as it is; a path that is not a file as 'missing:<path>' (never mistaken for an
        unchanged file)."""
        if not path:
            return None
        if str(path).startswith(("http://", "https://")):
            return str(path)
        p = Path(path)
        return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else f"missing:{path}"

    @classmethod
    def fingerprint(cls, inp: dict[str, Any]) -> dict[str, Any]:
        """What a job was made of, by variable: prompt, start frame, references, model, arguments (file hashes, so a
        frame overwritten in place counts as a change)."""
        named = dict(inp.get("inputs") or {})
        first_slot = next((k for k in ("first_image", "image_1") if k in named), None)
        images = list(inp.get("images") or [])
        start = named.pop(first_slot) if first_slot else (images.pop(0) if images else None)
        refs = sorted([str(cls._sha(f)) for f in images] + [f"{k}={cls._sha(v)}" for k, v in named.items()]
                      + [json.dumps(e, sort_keys=True) for e in inp.get("elements") or []]
                      + ([f"tail={cls._sha(inp['tail_image'])}"] if inp.get("tail_image") else []))
        return {"prompt": hashlib.sha256(inp["prompt"].encode()).hexdigest()[:16],
                "start_frame": cls._sha(start), "references": hashlib.sha256(json.dumps(refs).encode()).hexdigest()[:16],
                "model": f"{inp['command']}:{inp['model']}",
                "arguments": json.dumps(inp.get("arguments") or {}, sort_keys=True)}

    def _retry_check(self, inputs: dict[str, Any], ledger: dict[str, Any]) -> tuple[str | None, dict | None]:
        """(refusal, changes) of a later attempt under the retry policy; changes = the variables that really differ
        from the shot's previous charged attempt."""
        pol = inputs.get("retry_policy")
        def num(j):
            try:
                return int(j.get("attempt") or 0)
            except (TypeError, ValueError):
                return 0
        prev = sorted((j for j in ledger["jobs"].values() if j.get("shot_id") == inputs["shot_id"]
                       and j.get("state") != "submit_failed"), key=num)
        if not prev:
            return None, None
        now, last = self.fingerprint(inputs), prev[-1].get("fingerprint") or {}
        missing = [k for k, v in now.items() if isinstance(v, str) and v.startswith("missing:")]
        if pol and missing:
            return f"retry of {inputs['shot_id']}: input file not found ({', '.join(now[k] for k in missing)}): the " \
                   "changes cannot be verified; not submitted", None
        changed = sorted(k for k in now if last.get(k) != now[k]) if last else None
        if not pol:
            return None, {"changed": changed}
        r = inputs.get("retry") or {}
        code = r.get("failure_code")
        if code not in pol["failure_codes"]:
            return f"retry of {inputs['shot_id']}: give the failure code of attempt {prev[-1].get('attempt')} " \
                   f"(one of {pol['failure_codes']}); not submitted", None
        if code in (pol.get("no_retry_codes") or []):
            return f"retry of {inputs['shot_id']}: failure {code!r} is fixed in the grade, not by a new generation; " \
                   "not submitted", None
        if not str(r.get("observed") or "").strip():
            return f"retry of {inputs['shot_id']}: write what was observed (the hypothesis goes apart); not submitted", None
        declared = sorted(r.get("changed") or [])
        bad = [v for v in declared if v not in pol["variables"]]
        if bad:
            return f"retry of {inputs['shot_id']}: unknown changed variables {bad} (of {pol['variables']}); not submitted", None
        if changed is not None:
            if code == "stochastic" and changed:
                return f"retry of {inputs['shot_id']}: a stochastic failure is retried unchanged, but {changed} changed; " \
                       "not submitted", None
            if code != "stochastic" and not changed:
                return f"retry of {inputs['shot_id']}: failure {code!r} needs a change, but nothing differs from " \
                       f"attempt {prev[-1].get('attempt')}; not submitted", None
            if declared != changed and code != "stochastic":
                return f"retry of {inputs['shot_id']}: declared changes {declared}, real changes {changed}; not submitted", None
        if not _controlled() and len(prev) + 1 > int(pol["max_attempts"]) \
                and not str(r.get("owner_decision") or "").strip():
            # standalone only: in a controlled project the signed delegation's retry_limit (G-RETRY) is the limit,
            # and an agent-writable "owner words" field never extends it (FCC R-A4)
            return f"{inputs['shot_id']}: attempt {len(prev) + 1} is beyond {pol['max_attempts']}; the owner decides " \
                   "(retry.owner_decision with his words); not submitted", None
        return None, {"changed": changed, "one_variable": changed is not None and len(changed) <= 1}

    def _submit(self, inputs, ledger_path, key, ledger):
        """Budget/preflight checks, submit, ledger write. Returns the job dict or a refusing ToolResult."""
        refusal = self._controlled_refusal(inputs)
        if refusal:
            return ToolResult(success=False, error=refusal, data={"provider_submitted": False})
        refusal, changes = self._retry_check(inputs, ledger)
        if refusal:
            return ToolResult(success=False, error=refusal, data={"provider_submitted": False})
        if inputs.get("credit_cap") is not None:
            spent = sum(_credits(j.get("creditsConsumed")) or _credits(j.get("credits_charged")) or 0
                        for j in ledger["jobs"].values())
            est = self._estimate(inputs)
            if est is None:
                return ToolResult(success=False, error="credit_cap needs credits_per_second or max_credits_estimate",
                                  data={"provider_submitted": False})
            if spent + est > inputs["credit_cap"]:
                return ToolResult(success=False, error=f"credit cap: spent {spent} + est {est} > cap {inputs['credit_cap']}; not submitted",
                                  data={"provider_submitted": False})
        refusal = self._preflight_check(inputs) or self._analytics_budget_check(inputs)
        if refusal:
            return ToolResult(success=False, error=refusal, data={"provider_submitted": False})
        res = self._run(self._submit_args(inputs), 300)
        body = res.get("body") or {}
        if not isinstance(body, dict):  # error text from the CLI/server: nothing was charged
            body = {"_error_text": str(body)}
        gid = body.get("generationId") or body.get("generation_id")
        job = {"key": key, "shot_id": inputs["shot_id"], "attempt": inputs.get("attempt", 1),
               "command": inputs["command"], "model": inputs["model"], "prompt": inputs["prompt"],
               "images": inputs.get("images"), "tail_image": inputs.get("tail_image"),
               "inputs": inputs.get("inputs"), "arguments": inputs.get("arguments"),
               "elements": inputs.get("elements"), "output_path": inputs["output_path"],
               "submitted_at": _now(), "generationId": gid, "estimate": self._estimate(inputs),
               "estimate_basis": "upper_bound_unverified" if inputs.get("max_credits_estimate") is not None else
               ("verified_price" if inputs.get("credits_per_second") else None),
               "creditsConsumed": body.get("creditsConsumed"), "state": "submitted",
               "fingerprint": self.fingerprint(inputs), "prompt_version": inputs.get("prompt_version"),
               "retry": inputs.get("retry"), "changes": changes}
        if not gid:
            job.update(state="submit_failed", error=body.get("_error_text") or res.get("_stderr") or res.get("_stdout") or str(body)[:2000])
            ledger["jobs"][key] = job
            self._save(ledger_path, ledger, [key])
            return ToolResult(success=False, error=f"submit failed: {job['error']}", data={"job": job})
        ledger["jobs"][key] = job
        self._save(ledger_path, ledger, [key])  # persisted before polling: resumable, no duplicate charge
        try:   # production control: the job id and the provider-reported credits go into the instrument's store
            from lib.production_control.runtime import note_provider_job
            note_provider_job(gid, body.get("creditsConsumed"), tool="kling_cli_video", job_key=key)
        except Exception:
            pass
        return job

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        from jsonschema import ValidationError, validate

        try:
            validate(inputs, self.input_schema)
        except ValidationError as exc:
            return ToolResult(success=False, error=f"invalid inputs: {exc.message}", data={"provider_submitted": False})
        if inputs.get("inputs") and (inputs.get("images") or inputs.get("tail_image")):
            return ToolResult(success=False, error="use either named inputs or images/tail_image",
                              data={"provider_submitted": False})
        start = time.time()
        ledger_path = Path(inputs["jobs_ledger"])
        key = self.job_key(inputs)
        ledger = self._load(ledger_path)
        job = ledger["jobs"].get(key)

        try:
            from lib.production_control.runtime import current_decision
            dec = current_decision()
        except Exception:
            dec = None
        if dec is not None and getattr(dec, "resume", False):
            # controlled RESUME: the instrument's store names the provider job; poll/download it, never submit again
            gid = (dec.details or {}).get("provider_job")
            if not gid:
                return ToolResult(success=False, error="resume without a recorded provider job; not submitted",
                                  data={"provider_submitted": False})
            if not job or job.get("generationId") != gid or job.get("state") in ("failed", "submit_failed"):
                job = {"key": key, "shot_id": inputs["shot_id"], "attempt": inputs.get("attempt", 1),
                       "command": inputs["command"], "model": inputs["model"], "prompt": inputs["prompt"],
                       "output_path": inputs["output_path"], "generationId": gid, "state": "submitted",
                       "resumed_from_control_store": True}
                ledger["jobs"][key] = job
                self._save(ledger_path, ledger, [key])
        if job and job.get("state") == "downloaded" and Path(job["file"]).is_file():
            return ToolResult(success=True, data={"job": job, "resumed": True, "note": "already downloaded"})
        if job and job.get("state") in ("failed", "submit_failed"):
            return ToolResult(success=False, error=f"job {key} previously {job['state']}; "
                              "use a new attempt number after deciding why it failed",
                              data={"job": job, "provider_submitted": False})

        if not job and dec is not None and getattr(dec, "resume", False):
            return ToolResult(success=False, error="resume never submits", data={"provider_submitted": False})
        if not job:
            # one paid submit at a time across processes: budget check → submit → ledger write under one lock
            # (review finding #8); released before polling
            import fcntl
            lock_path = Path(inputs["jobs_ledger"]).with_name(".kling_submit.lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with open(lock_path, "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    ledger = self._load(ledger_path)          # re-read under the lock: another process may have written
                    job = ledger["jobs"].get(key)
                    if not job:
                        r = self._submit(inputs, ledger_path, key, ledger)
                        if isinstance(r, ToolResult):
                            return r
                        job = r
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)

        res = self._run(["query_tasks", job["generationId"], f"--poll={inputs.get('poll_seconds', 900)}"],
                        inputs.get("poll_seconds", 900) + 120)
        body = res.get("body") or {}
        if "generations" in body:  # --poll response: {polled, timedOut, generations: [{status, result}]}
            gens = [g for g in body["generations"] if g.get("generationId") == job["generationId"]] or body["generations"]
            g = gens[0] if gens else {}
            body = {**(g.get("result") or {}), "status": (g.get("result") or {}).get("status") or g.get("status")}
        status = str(body.get("status", "")).lower()
        job["last_status"] = body.get("status")
        job["polled_at"] = _now()
        image_job = inputs["command"] in ("image_to_image", "text_to_image")
        kind = "image" if image_job else "video"
        works = [w for w in body.get("works") or [] if w.get("contentType", kind) == kind]
        if status in DONE and works:
            out = Path(inputs["output_path"])
            files = []
            for n, w in enumerate(works if image_job else works[:1], 1):
                dest = out if (not image_job or len(works) == 1) else out.with_name(f"{out.stem}_{n}{out.suffix}")
                self._download(w.get("urlWithoutWatermark") or w.get("url"), dest)
                files.append(str(dest))
            job.update(state="downloaded", file=files[0], files=files,
                       watermark_free=all(bool(w.get("urlWithoutWatermark")) for w in works),
                       finished_at=_now(), finishTime=body.get("finishTime"))
            self._settle_credits(job, body, inputs)
            sidecar = Path(str(out) + ".json")
            sidecar.write_text(json.dumps({"tool": self.name, "provider": "kling (official CLI, subscription)",
                                           **{k: job[k] for k in job if k != "error"}}, indent=2,
                                          ensure_ascii=False) + "\n")
            ledger["jobs"][key] = job
            self._save(ledger_path, ledger, [key])
            return ToolResult(success=True, data={"job": job, "output": str(out), "provenance_path": str(sidecar),
                                                  "credits_consumed": job.get("creditsConsumed"),
                                                  "credits_charged": job.get("credits_charged"),
                                                  "credits_basis": job.get("credits_basis")},
                              duration_seconds=round(time.time() - start, 2))
        if status in FAILED or (status in DONE and not works):
            job.update(state="failed", error=str(body)[:2000])
        else:
            job["state"] = "pending"  # timeout: run again with the same inputs to keep polling
        ledger["jobs"][key] = job
        self._save(ledger_path, ledger, [key])
        return ToolResult(success=False, error=f"generation {job['generationId']} {job['state']} "
                          f"(status {body.get('status')})", data={"job": job})
