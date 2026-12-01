"""Run reference-image jobs through ``comfyui_qwen_image`` and register results.

Usage::

    python -m lib.reference_jobs run <jobs.json> --registry <registry.json> --season 1 [--only ID ...]

``jobs.json``::

    {"defaults": {"category": "character", "width": 896, "height": 1152},
     "jobs": [
       {"asset_id": "s01-character-anna-master_portrait-v01",
        "subject": "anna", "description": "...", "mode": "generate",
        "prompt": "...", "seed": 1982001, "output_path": "/abs/out.png"},
       {"asset_id": "s01-character-anna-fullbody_34-v01", "subject": "anna",
        "mode": "edit", "reference_asset_ids": ["s01-character-anna-master_portrait-v01"],
        "prompt": "...", "seed": 1982002, "output_path": "/abs/out2.png"}]}

* Jobs already in the registry are skipped (never regenerate silently).
* ``reference_asset_ids`` resolve to registry file paths, so derived views are
  always conditioned on the registered master, never on a loose file.
* Registered records hold only real data from the tool's provenance sidecar.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from lib.asset_registry import AssetRegistry, RegistryError

JOB_KEYS = {"asset_id", "category", "subject", "description", "mode", "prompt", "negative_prompt",
            "reference_asset_ids", "width", "height", "steps", "cfg", "shift", "seed", "output_path",
            "notes", "denoise", "base_latent"}
TOOL_KEYS = ("mode", "prompt", "negative_prompt", "width", "height", "steps", "cfg", "shift", "seed",
             "output_path", "denoise", "base_latent")


def _jobs(spec: dict[str, Any]) -> list[dict[str, Any]]:
    defaults = spec.get("defaults", {})
    out = []
    for raw in spec["jobs"]:
        job = {**defaults, **raw}
        unknown = set(job) - JOB_KEYS
        if unknown:
            raise RegistryError(f"{job.get('asset_id')}: unknown job keys {sorted(unknown)}")
        for key in ("asset_id", "category", "subject", "description", "prompt", "output_path", "seed"):
            if key not in job:
                raise RegistryError(f"{job.get('asset_id')}: missing {key}")
        out.append(job)
    return out


def _register(reg: AssetRegistry, aid: str, job: dict[str, Any], prov: dict[str, Any],
              file_path: str, sidecar: str, cost: Any) -> None:
    gp = {k: prov[k] for k in ("mode", "prompt", "negative_prompt", "width", "height", "steps", "cfg",
                               "shift", "denoise", "base_latent", "sampler", "scheduler", "workflow_hash")
          if k in prov}
    reg.register(
        aid, category=job["category"], character_or_location=job["subject"],
        description=job["description"], file_path=file_path,
        source_model=prov.get("model"), provider=prov.get("provider"),
        model_version=prov.get("model_files"),
        generation_parameters=gp | {"provenance_sidecar": sidecar},
        seed=prov.get("seed"), reference_dependencies=job.get("reference_asset_ids", []),
        generation_cost_usd=cost, created_at=prov.get("created_at"), notes=job.get("notes"),
    )


def reconcile(root: Path, registry_path: Path, season: int) -> list[str]:
    """Register every generated file under *root* that a jobs*.json describes,
    has a provenance sidecar, and is missing from the registry."""
    reg = AssetRegistry(registry_path, season=season)
    added = []
    for jf in sorted(Path(root).rglob("jobs*.json")):
        try:
            jobs = _jobs(json.loads(jf.read_text(encoding="utf-8")))
        except (RegistryError, KeyError, json.JSONDecodeError):
            continue
        for job in jobs:
            out, side = Path(job["output_path"]), Path(job["output_path"] + ".json")
            if not (out.is_file() and side.is_file()):
                continue
            with reg.transaction():
                if job["asset_id"] in reg.assets:
                    continue
                prov = json.loads(side.read_text(encoding="utf-8"))
                _register(reg, job["asset_id"], job, prov, str(out), str(side), prov.get("cost_usd"))
                added.append(job["asset_id"])
    return added


def run(jobs_path: Path, registry_path: Path, season: int, only: set[str] | None = None,
        tool: Any = None) -> list[dict[str, Any]]:
    if tool is None:
        from tools.graphics.comfyui_qwen_image import ComfyUIQwenImage

        tool = ComfyUIQwenImage()
    reg = AssetRegistry(registry_path, season=season)
    report = []
    for job in _jobs(json.loads(Path(jobs_path).read_text(encoding="utf-8"))):
        aid = job["asset_id"]
        if only and aid not in only:
            continue
        reg.reload()
        if aid in reg.assets:
            report.append({"asset_id": aid, "result": "skipped (already registered)"})
            continue
        out, side = Path(job["output_path"]), Path(job["output_path"] + ".json")
        if out.is_file() and side.is_file():
            # generated earlier but never registered (crash / lost write): register, don't regenerate
            prov = json.loads(side.read_text(encoding="utf-8"))
            with reg.transaction():
                if aid not in reg.assets:
                    _register(reg, aid, job, prov, str(out), str(side), prov.get("cost_usd"))
            report.append({"asset_id": aid, "result": "registered existing file"})
            continue
        refs = [reg.get(r)["file_path"] for r in job.get("reference_asset_ids", [])]
        inputs = {k: job[k] for k in TOOL_KEYS if k in job}
        inputs.setdefault("mode", "edit" if refs else "generate")
        if refs:
            inputs["reference_images"] = refs
        res = tool.execute(inputs)
        if not res.success:
            report.append({"asset_id": aid, "result": "failed", "error": res.error})
            continue
        prov = res.data["provenance"]
        with reg.transaction():
            _register(reg, aid, job, prov, res.data["output"], res.data["provenance_path"], res.cost_usd)
        report.append({"asset_id": aid, "result": "generated", "file": res.data["output"],
                       "seconds": res.duration_seconds, "seed": prov["seed"]})
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lib.reference_jobs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("jobs", type=Path)
    r.add_argument("--registry", type=Path, required=True)
    r.add_argument("--season", type=int, required=True)
    r.add_argument("--only", nargs="*")
    c = sub.add_parser("reconcile")
    c.add_argument("root", type=Path)
    c.add_argument("--registry", type=Path, required=True)
    c.add_argument("--season", type=int, required=True)
    a = ap.parse_args(argv)
    if a.cmd == "reconcile":
        added = reconcile(a.root, a.registry, a.season)
        print(json.dumps({"registered": added}, indent=2))
        return 0
    report = run(a.jobs, a.registry, a.season, set(a.only) if a.only else None)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if all(x["result"] != "failed" for x in report) else 1


if __name__ == "__main__":
    sys.exit(main())
