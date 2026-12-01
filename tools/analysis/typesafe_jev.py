"""TypeSafe AI System One (model Jev): structured judgments over production material — yes/no probabilities (noul),
one-of-N labels (choice), ordered scores (score) and boxes on an image (box).

POST https://api.typesafe.ai/v1/systemone, ``Authorization: Bearer $TYPESAFE_API_KEY`` (docs.typesafe.ai, read
2026-12-01). The key is read from the environment that OpenMontage loads from its ``.env`` (in broker mode only the
broker holds it); agents call this tool through ``bin/om typesafe_jev`` under production control (operation
``analysis.external``), never the API directly.

Billing: input tokens only, $42 per billion (models.md, 2026-12-01); output tokens are free. The actual charge is
computed from the response's ``usage.input_tokens``. Images: PNG/JPEG, ≤ 16 MiB, each side 280–1568 px, 78,400 to
2,458,624 pixels (images.md); they are checked here before anything is sent. The images API is labelled
"Dreamer-ready" (not production-ready) by the provider.
"""
from __future__ import annotations

import base64
import json
import math
import os
import time
from pathlib import Path
from typing import Any

import requests
from jsonschema import validate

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

URL = "https://api.typesafe.ai/v1/systemone"
USD_PER_INPUT_TOKEN = 42 / 1e9          # models.md, 2026-12-01: $42 per billion input tokens, output free
IMAGE_HEADER = "TypeSafe-Danger-Zone-Images"
MAX_IMAGE_BYTES = 16 * 1024 * 1024
SIDE_MIN, SIDE_MAX = 280, 1568
PIXELS_MIN, PIXELS_MAX = 78_400, 2_458_624
MAX_IMAGES = 16
# The text part (model + state + questions as JSON) is capped so a call stays far below the binding's fixed 1-cent
# reservation: 150 KB is at most ~150k tokens even at 1 byte/token (≈ $0.0063); the API's own default context limit is
# 64k tokens per request. Long-context mode (262k) is deliberately not offered.
MAX_TEXT_BYTES = 150_000
# Upper-bound token guesses for the estimate only (the charge uses the provider's count): ~1 token per 3 bytes of
# JSON text, an image counted as if it were 1 token per 400 pixels (≈ 6,150 tokens for the largest allowed image).
TEXT_BYTES_PER_TOKEN = 3
PIXELS_PER_TOKEN = 400
QUESTION_TYPES = ("noul", "choice", "score", "box")
# HTTP statuses the API documents as a refusal of the request (errors.md): nothing was processed or billed, so
# production control may release the reservation. 429/529, 5xx and timeouts stay "maybe submitted".
REFUSED_STATUSES = {400, 401, 413, 415, 422}
ERROR_CHARS = 400


class _NotSubmitted(Exception):
    """The provider refused the request without processing it."""


class TypeSafeJev(BaseTool):
    name = "typesafe_jev"
    version = "0.1.0"
    tier = ToolTier.ANALYZE
    capability = "analysis"                       # → operation analysis.external (production control)
    provider = "typesafe"
    credential = "TYPESAFE_API_KEY"
    runtime = ToolRuntime.API
    billing = "paid"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.STOCHASTIC
    resource_profile = ResourceProfile(network_required=True)
    retry_policy = RetryPolicy(max_retries=0)      # retries are production control's (retry_limit), never silent
    dependencies = ["env:TYPESAFE_API_KEY"]
    install_instructions = "Set TYPESAFE_API_KEY in OpenMontage/.env (key from https://console.typesafe.ai/keys)."
    capabilities = ["classify", "score", "yes_no_probability", "image_box"]
    side_effects = ["calls the paid TypeSafe System One API (input tokens)", "uploads the listed images",
                    "writes the answers JSON to output_path"]
    idempotency_key_fields = ["model", "state", "questions", "images"]

    input_schema = {
        "type": "object",
        "required": ["state", "questions", "output_path"],
        "additionalProperties": False,
        "properties": {
            "model": {"type": "string", "pattern": "^jev-[a-z0-9.\\-]+$", "default": "jev-latest"},
            "state": {"type": ["string", "object", "array"]},
            "questions": {
                "type": "object",
                "minProperties": 1,
                "additionalProperties": {
                    "type": "object",
                    "required": ["type"],
                    "properties": {"type": {"enum": list(QUESTION_TYPES)}},
                },
            },
            "images": {
                "type": "array",
                "maxItems": MAX_IMAGES,
                "description": "Project image files; `key` is the name the state/questions use to refer to it.",
                "items": {
                    "type": "object",
                    "required": ["key", "path"],
                    "additionalProperties": False,
                    "properties": {"key": {"type": "string", "pattern": "^[A-Za-z0-9_.\\-]{1,64}$"},
                                   "path": {"type": "string"}},
                },
            },
            "timeout_seconds": {"type": "number", "minimum": 5, "maximum": 600, "default": 120},
            "output_path": {"type": "string", "pattern": "\\.json$"},
        },
    }

    def get_status(self) -> ToolStatus:
        return ToolStatus.AVAILABLE if os.getenv(self.credential) else ToolStatus.UNAVAILABLE

    # ---- inputs ----

    @staticmethod
    def _image(path: Path) -> tuple[bytes, str, int, int]:
        """The bytes that will be uploaded (read once, so checks and upload see the same file) and their format/size."""
        import io

        from PIL import Image

        if not path.is_file():
            raise ValueError(f"image {path} does not exist")
        data = path.read_bytes()
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError(f"image {path} is larger than 16 MiB")
        try:
            with Image.open(io.BytesIO(data)) as im:
                fmt, (w, h) = (im.format or "").upper(), im.size
                if getattr(im, "is_animated", False):
                    raise ValueError(f"image {path} is animated (still images only)")
                orientation = im.getexif().get(0x0112, 1) if fmt == "JPEG" else 1
                im.load()                                   # a truncated or corrupt file fails here, not at the API
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"image {path} cannot be decoded ({type(exc).__name__})") from None
        if fmt not in ("PNG", "JPEG"):
            raise ValueError(f"image {path} is {fmt or 'unknown'}; PNG or JPEG only")
        if orientation not in (None, 1):
            raise ValueError(f"image {path} carries EXIF orientation {orientation}; the API strips EXIF, so rotate the "
                             "pixels first")
        if not (SIDE_MIN <= w <= SIDE_MAX and SIDE_MIN <= h <= SIDE_MAX):
            raise ValueError(f"image {path} is {w}x{h}; each side must be {SIDE_MIN}-{SIDE_MAX} px (resize first)")
        if not (PIXELS_MIN <= w * h <= PIXELS_MAX):
            raise ValueError(f"image {path} has {w * h} pixels; allowed {PIXELS_MIN}-{PIXELS_MAX}")
        return data, ("png" if fmt == "PNG" else "jpg"), w, h

    @staticmethod
    def _output(path: str) -> Path:
        """output_path stays inside the working directory (the project root when run through bin/om)."""
        root = Path.cwd().resolve()
        out = (root / path).resolve()
        if not out.is_relative_to(root):
            raise ValueError(f"output_path {path} is outside the working directory {root}")
        return out

    def _checked(self, inputs: dict[str, Any]):
        try:
            validate(inputs, self.input_schema)
        except Exception as exc:     # jsonschema echoes the offending value (possibly long state text): keep it short
            raise ValueError(f"inputs do not match the schema: {str(exc).splitlines()[0][:ERROR_CHARS]}") from None
        body = {"model": inputs.get("model", "jev-latest"), "state": inputs["state"], "questions": inputs["questions"]}
        text = json.dumps(body, ensure_ascii=False)
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError(f"state + questions are {len(text.encode('utf-8'))} bytes; at most {MAX_TEXT_BYTES} "
                             "(send only the relevant part)")
        images, keys = [], set()
        for item in inputs.get("images") or []:
            if item["key"] in keys:
                raise ValueError(f"image key {item['key']!r} is used twice")
            keys.add(item["key"])
            if item["key"] not in text:
                raise ValueError(f"image key {item['key']!r} is not referenced in state or questions (its tokens "
                                 "would be paid for nothing)")
            p = Path(item["path"]).resolve()
            data, fmt, w, h = self._image(p)
            images.append((item["key"], p, data, fmt, w, h))
        if any(q["type"] == "box" for q in inputs["questions"].values()) and not images:
            raise ValueError("a box question needs at least one image")
        return body, images, self._output(inputs["output_path"])

    def estimate_cost(self, inputs: dict[str, Any]) -> float:
        """Upper-bound USD guess; raises on inputs that would be refused before sending."""
        body, images, _ = self._checked(inputs)
        text_tokens = len(json.dumps(body, ensure_ascii=False).encode("utf-8")) / TEXT_BYTES_PER_TOKEN
        image_tokens = sum(w * h / PIXELS_PER_TOKEN for *_, w, h in images)
        return round((text_tokens + image_tokens) * USD_PER_INPUT_TOKEN, 8)

    @staticmethod
    def _cost(usage: Any) -> float | None:
        tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
        if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
            return round(tokens * USD_PER_INPUT_TOKEN, 8)
        return None

    # ---- call ----

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        t0 = time.monotonic()
        stage, cost = "validate", None
        try:
            body, images, out = self._checked(inputs)
            key = os.getenv(self.credential)
            if not key:
                raise ValueError(self.install_instructions)
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            if images:
                headers[IMAGE_HEADER] = "true"
                body["assets"] = {k: {"type": "image", "format": fmt,
                                      "data_base64": base64.b64encode(data).decode("ascii")}
                                  for k, _, data, fmt, _, _ in images}
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            stage = "provider"
            r = requests.post(URL, headers=headers, data=payload, timeout=float(inputs.get("timeout_seconds", 120)))
            if r.status_code in REFUSED_STATUSES:
                raise _NotSubmitted(f"TypeSafe refused the request ({r.status_code}): {r.text[:ERROR_CHARS]}")
            if r.status_code != 200:
                # never echo request headers; the body of an error reply carries no secret
                raise RuntimeError(f"TypeSafe {r.status_code}: {r.text[:ERROR_CHARS]}")
            try:
                reply = r.json()
            except ValueError:
                raise RuntimeError(f"TypeSafe 200 reply is not JSON: {r.text[:ERROR_CHARS]}") from None
            if not isinstance(reply, dict):
                raise RuntimeError("TypeSafe 200 reply is not a JSON object")
            answers, usage = reply.get("answers"), reply.get("usage")
            cost = self._cost(usage)
            if not isinstance(answers, dict) or set(answers) != set(inputs["questions"]):
                raise RuntimeError("TypeSafe reply does not answer exactly the questions asked: "
                                   f"{sorted(answers) if isinstance(answers, dict) else type(answers).__name__}")
            out.parent.mkdir(parents=True, exist_ok=True)
            record = {"provider": self.provider, "model": reply.get("model"), "answers": answers, "usage": usage,
                      "cost_usd": cost, "questions": inputs["questions"],
                      "images": [{"key": k, "path": str(p), "size": [w, h]} for k, p, _, _, w, h in images]}
            tmp = out.with_name(out.name + ".part")
            tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(out)
            return ToolResult(success=True, data={"output": str(out), "model": reply.get("model"), "answers": answers,
                                                  "usage": usage, "cost_status": "provider_tokens" if cost is not None
                                                  else "unreported"},
                              artifacts=[str(out)], cost_usd=cost, model=reply.get("model"),
                              duration_seconds=round(time.monotonic() - t0, 2))
        except Exception as exc:
            # Not submitted (production control releases the reservation): refused before sending, or refused by the
            # provider without processing. Otherwise the call may have been processed; a known token count is charged.
            not_submitted = stage == "validate" or isinstance(exc, _NotSubmitted)
            return ToolResult(success=False, error=f"{self.name}: {type(exc).__name__}: {str(exc)[:ERROR_CHARS + 100]}",
                              data={"provider_submitted": False} if not_submitted else {},
                              cost_usd=cost, duration_seconds=round(time.monotonic() - t0, 2))

    def control_actual_charge(self, result: ToolResult, resource: str) -> float | None:
        cost = result.cost_usd
        if resource == "usd" and isinstance(cost, (int, float)) and math.isfinite(cost) and cost >= 0:
            return float(cost)
        return None
