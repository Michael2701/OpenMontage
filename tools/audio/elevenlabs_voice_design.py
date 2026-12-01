"""Design original synthetic voices with ElevenLabs Voice Design (text-to-voice).

Two modes:

* ``design`` — one voice description + sample text -> up to 3 preview voices.
  Each preview is written as ``<output_dir>/<name>_p<N>.mp3``, and a
  ``<name>_design.json`` sidecar records the request, every
  ``generated_voice_id`` and file path. Previews are temporary on ElevenLabs'
  side: save the chosen one before it expires.
* ``save`` — turn one ``generated_voice_id`` into a permanent voice in the
  account (``voice_id`` returned), so later TTS calls are reproducible.

Voices are synthetic and made from a text description only (no cloning).
Calls spend account credits. ElevenLabs does not return a dollar price per
call, so ``cost_usd`` stays ``None`` and ``data.billing`` records the
characters sent; never invent a price.

Key: ``ELEVENLABS_API_KEY`` (loaded from ``.env`` by ``tools.base_tool``).
"""

from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ElevenLabsVoiceDesign(BaseTool):
    name = "elevenlabs_voice_design"
    version = "0.1.0"
    tier = ToolTier.VOICE
    capability = "voice_design"
    provider = "elevenlabs"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.STOCHASTIC
    runtime = ToolRuntime.API
    dependencies = ["env:ELEVENLABS_API_KEY", "python:elevenlabs"]
    install_instructions = (
        "pip install elevenlabs; run `npx -y @elevenlabs/cli@latest onboard init` in the project "
        "folder to sign in and store ELEVENLABS_API_KEY in .env"
    )
    agent_skills = ["elevenlabs"]
    capabilities = ["voice_design", "voice_creation"]
    supports = {"voice_cloning": False, "seed": True, "offline": False}
    best_for = ["original character voices for a series, designed from a text brief"]
    not_good_for = ["cloning a real person's voice", "offline work"]
    resource_profile = ResourceProfile(cpu_cores=1, ram_mb=256, vram_mb=0, disk_mb=50,
                                       network_required=True)
    retry_policy = RetryPolicy(max_retries=0)
    side_effects = ["spends ElevenLabs credits", "writes preview mp3s and a JSON sidecar",
                    "save mode adds a voice to the ElevenLabs account"]
    user_visible_verification = ["Listen to every preview: age, gender, accent, artefacts"]

    input_schema = {
        "type": "object",
        "required": ["mode"],
        "properties": {
            "mode": {"type": "string", "enum": ["design", "save"]},
            "voice_description": {"type": "string", "minLength": 20, "maxLength": 1000},
            "text": {"type": "string", "minLength": 100, "maxLength": 1000,
                     "description": "design: sample text the previews read (100-1000 chars)"},
            "model_id": {"type": "string", "enum": ["eleven_ttv_v3", "eleven_multilingual_ttv_v2"],
                         "default": "eleven_ttv_v3"},
            "seed": {"type": "integer", "minimum": 0},
            "guidance_scale": {"type": "number"},
            "loudness": {"type": "number", "minimum": -1, "maximum": 1},
            "name": {"type": "string", "pattern": "^[a-z0-9_]+$",
                     "description": "design: file stem; save: voice name in the account"},
            "output_dir": {"type": "string"},
            "generated_voice_id": {"type": "string", "description": "save: preview to keep"},
            "labels": {"type": "object"},
        },
    }

    def __init__(self, client: Any = None) -> None:
        super().__init__()
        self._client = client

    def _api(self) -> Any:
        if self._client is None:
            from elevenlabs import ElevenLabs

            self._client = ElevenLabs()  # reads ELEVENLABS_API_KEY
        return self._client

    def get_status(self) -> ToolStatus:
        if not os.environ.get("ELEVENLABS_API_KEY"):
            return ToolStatus.UNAVAILABLE
        try:
            import elevenlabs  # noqa: F401
        except ImportError:
            return ToolStatus.UNAVAILABLE
        return ToolStatus.AVAILABLE

    def estimate_cost(self, inputs: dict[str, Any]) -> float | None:
        return None  # billed in plan credits; no per-call dollar price from the API

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        from jsonschema import ValidationError, validate

        try:
            validate(inputs, self.input_schema)
        except ValidationError as exc:
            return ToolResult(success=False, error=f"invalid inputs: {exc.message}")
        start = time.time()
        try:
            res = self._design(inputs) if inputs["mode"] == "design" else self._save(inputs)
        except Exception as exc:  # API / network errors are reported, never retried silently
            return ToolResult(success=False, error=f"{inputs['mode']} failed: {exc}")
        res.duration_seconds = round(time.time() - start, 2)
        return res

    def _design(self, inp: dict[str, Any]) -> ToolResult:
        for key in ("voice_description", "text", "name", "output_dir"):
            if not inp.get(key):
                return ToolResult(success=False, error=f"design needs {key}")
        out_dir = Path(inp["output_dir"])
        sidecar = out_dir / f"{inp['name']}_design.json"
        if sidecar.exists():
            return ToolResult(success=False, error=f"{sidecar} exists; use a new name (never overwrite)")
        req = {k: inp[k] for k in ("voice_description", "text", "seed", "guidance_scale", "loudness")
               if k in inp}
        req["model_id"] = inp.get("model_id", "eleven_ttv_v3")
        resp = self._api().text_to_voice.design(**req)
        out_dir.mkdir(parents=True, exist_ok=True)
        previews = []
        for n, p in enumerate(resp.previews, 1):
            path = out_dir / f"{inp['name']}_p{n}.mp3"
            path.write_bytes(base64.b64decode(p.audio_base_64))
            previews.append({"preview": n, "generated_voice_id": p.generated_voice_id,
                             "file": str(path), "duration_secs": getattr(p, "duration_secs", None),
                             "language": getattr(p, "language", None)})
        prov = {"tool": self.name, "provider": self.provider, "mode": "design", "request": req,
                "previews": previews, "created_at": _now(),
                "billing": {"characters_sent": len(req["text"]) + len(req["voice_description"]),
                            "cost_usd": None}}
        sidecar.write_text(json.dumps(prov, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return ToolResult(success=True, data={"previews": previews, "provenance": prov,
                                              "provenance_path": str(sidecar), "billing": prov["billing"]},
                          cost_usd=None)

    def _save(self, inp: dict[str, Any]) -> ToolResult:
        for key in ("generated_voice_id", "name", "voice_description"):
            if not inp.get(key):
                return ToolResult(success=False, error=f"save needs {key}")
        voice = self._api().text_to_voice.create(
            voice_name=inp["name"], voice_description=inp["voice_description"],
            generated_voice_id=inp["generated_voice_id"], labels=inp.get("labels") or {})
        data = {"voice_id": voice.voice_id, "name": inp["name"],
                "generated_voice_id": inp["generated_voice_id"],
                "voice_description": inp["voice_description"], "created_at": _now()}
        return ToolResult(success=True, data=data, cost_usd=None)
