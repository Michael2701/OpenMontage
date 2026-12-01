"""ElevenLabs text-to-sound-effects (POST /v1/sound-generation): effects, ambience beds, non-speech vocal takes.

Added for controlled production (Phase 4): project scripts that called this endpoint directly (the series r2/sound.py)
now run it through BaseTool.execute, so owner authority, the signed budget and retry limits apply, and in broker
mode only the broker holds the key.
"""
from __future__ import annotations

from typing import Any

import requests

from tools.audio._speech_api import SpeechAPI
from tools.base_tool import ToolResult

URL = "https://api.elevenlabs.io/v1/sound-generation"


class ElevenLabsSFX(SpeechAPI):
    name = "elevenlabs_sfx"
    capability = "sound_effects"
    capabilities = ["text_to_sound_effects", "ambience", "loop"]
    provider = "elevenlabs"
    credential = "ELEVENLABS_API_KEY"
    dependencies = ["env:ELEVENLABS_API_KEY"]
    install_instructions = "Set ELEVENLABS_API_KEY (Sound Effects access)."
    side_effects = ["calls the paid ElevenLabs sound-generation API (credits)", "writes an mp3 to output_path"]
    input_schema = {
        "type": "object",
        "required": ["text", "output_path"],
        "properties": {
            "text": {"type": "string", "minLength": 1},
            "model_id": {"type": "string"},
            "duration_seconds": {"type": "number", "minimum": 0.5, "maximum": 30},
            "prompt_influence": {"type": "number", "minimum": 0, "maximum": 1},
            "loop": {"type": "boolean"},
            "output_path": {"type": "string"},
        },
    }

    def generate(self, inputs: dict[str, Any], key: str) -> ToolResult:
        body = {k: inputs[k] for k in ("text", "model_id", "duration_seconds", "prompt_influence", "loop")
                if k in inputs}
        r = requests.post(URL, headers={"xi-api-key": key, "Content-Type": "application/json"}, json=body,
                          timeout=180)
        if r.status_code != 200:
            raise RuntimeError(f"ElevenLabs {r.status_code}: {r.text[:300]}")
        cost = r.headers.get("character-cost") or r.headers.get("x-character-count")
        res = self.save_audio(inputs, r.content, model=inputs.get("model_id", "service-default"), suffix=".mp3",
                              extra={"request": body, "credits_reported": cost})
        return res

    def control_actual_charge(self, result: ToolResult, resource: str):
        v = (result.data or {}).get("credits_reported")
        try:
            return float(v) if v is not None and resource in ("elevenlabs_chars", "elevenlabs_credits") else None
        except (TypeError, ValueError):
            return None
