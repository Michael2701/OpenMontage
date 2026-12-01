"""Local Qwen-Image generation and reference-conditioned editing via ComfyUI.

Two modes, both on a local ComfyUI server (``COMFYUI_IMAGE_SERVER_URL`` or
``COMFYUI_SERVER_URL``):

* ``generate`` — text-to-image with **Qwen-Image-2512** (Apache-2.0).
* ``refine``   — hi-res detail pass: upscale one image (lanczos) to the target
  size and re-sample it with Qwen-Image-2512 at low denoise (0.25–0.45), which
  adds real detail instead of stretching pixels. Use after ``generate``/``edit``
  to reach 2K+ deliverables.
* ``edit``     — 1–3 reference images + instruction with
  **Qwen-Image-Edit-2511** (Apache-2.0). This is the identity-preserving path:
  derive turnarounds, expressions and costume variants from one approved
  master image instead of re-describing the character from scratch.

Both licenses permit commercial use of the weights and outputs. (Qwen-Image-2.1,
used by ``qwen_image_21``, is research/non-commercial only — do not substitute it
on commercial projects.)

The ComfyUI graph is built in code with fixed node ids, so every run's exact
submitted workflow, models, seed and sampler settings are returned in
``data.provenance`` and written to a ``<output>.json`` sidecar for
reproducibility.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tools._comfyui.client import ComfyUIClient, ComfyUIError
from tools._comfyui.metadata import COMFYUI_SETUP_OFFER, workflow_hash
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

HF = "https://huggingface.co/Comfy-Org"
MODEL_STACK: dict[str, dict[str, str]] = {
    "t2i_unet": {
        "name": "qwen_image_2512_fp8_e4m3fn.safetensors",
        "folder": "diffusion_models",
        "url": f"{HF}/Qwen-Image_ComfyUI/resolve/main/split_files/diffusion_models/qwen_image_2512_fp8_e4m3fn.safetensors",
        "license": "apache-2.0 (Qwen/Qwen-Image-2512)",
    },
    "edit_unet": {
        "name": "qwen_image_edit_2511_fp8mixed.safetensors",
        "folder": "diffusion_models",
        "url": f"{HF}/Qwen-Image-Edit_ComfyUI/resolve/main/split_files/diffusion_models/qwen_image_edit_2511_fp8mixed.safetensors",
        "license": "apache-2.0 (Qwen/Qwen-Image-Edit-2511)",
    },
    "text_encoder": {
        "name": "qwen_2.5_vl_7b_fp8_scaled.safetensors",
        "folder": "text_encoders",
        "url": f"{HF}/Qwen-Image_ComfyUI/resolve/main/split_files/text_encoders/qwen_2.5_vl_7b_fp8_scaled.safetensors",
        "license": "apache-2.0 (Qwen2.5-VL)",
    },
    "vae": {
        "name": "qwen_image_vae.safetensors",
        "folder": "vae",
        "url": f"{HF}/Qwen-Image_ComfyUI/resolve/main/split_files/vae/qwen_image_vae.safetensors",
        "license": "apache-2.0",
    },
}
MODEL_IDS = {"generate": "qwen-image-2512", "edit": "qwen-image-edit-2511", "refine": "qwen-image-2512"}

DEFAULTS = {
    "generate": {"steps": 50, "cfg": 4.0, "shift": 3.1},
    "edit": {"steps": 40, "cfg": 4.0, "shift": 3.1},
    "refine": {"steps": 30, "cfg": 3.0, "shift": 3.1, "denoise": 0.35},
}
DEFAULT_NEGATIVE = (
    "low quality, blurry, deformed hands, extra fingers, distorted face, "
    "asymmetric eyes, watermark, text, logo, oversaturated, plastic skin, cgi"
)


def build_workflow(
    mode: str,
    *,
    prompt: str,
    negative_prompt: str,
    width: int,
    height: int,
    seed: int,
    steps: int,
    cfg: float,
    shift: float,
    reference_names: list[str] | None = None,
    filename_prefix: str = "om_qwen",
    denoise: float = 1.0,
    mask_name: str | None = None,
    feather: int = 12,
    lora: str | None = None,
    lora_strength: float = 1.0,
    base_latent: bool = False,
) -> dict[str, Any]:
    """Return a ComfyUI API-format graph. Output node id is always ``"10"``.

    base_latent (edit only): image1 is VAE-encoded at exactly the output size and used both as the start latent and
    as the first ReferenceLatent; the other references get their own ReferenceLatent at ~1 MP; the text encoder sees
    the images without the VAE (no 1-MP image1 latent on another grid than the output); the negative is the zeroed
    positive. This is the wiring of the official 2511 template and the ComfyUI maintainer's advice (ComfyUI PR
    #10245): a 1-MP image1 latent sampled on a larger output grid makes the model re-synthesise the scene instead
    of editing it. image1 must already have the output's aspect ratio (the tool checks it; nothing is cropped).

    inpaint: an edit (image1 = the base frame, image2/3 = identity/prop references) where noise is applied only
    inside the mask (white = change) and the result is composited back through the feathered mask, so every pixel
    outside the mask stays the base frame's own pixel. Used to place people/props exactly where the scene pack says
    without letting the model move furniture (S01E01: K-003, K-014)."""
    inpaint = mode == "inpaint"
    if inpaint:
        mode = "edit"
    unet = MODEL_STACK["edit_unet" if mode == "edit" else "t2i_unet"]["name"]
    wf: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {
            "clip_name": MODEL_STACK["text_encoder"]["name"], "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": MODEL_STACK["vae"]["name"]}},
        "4": {"class_type": "ModelSamplingAuraFlow", "inputs": {"model": ["30", 0] if lora else ["1", 0], "shift": shift}},
        "7": {"class_type": "EmptySD3LatentImage", "inputs": {
            "width": width, "height": height, "batch_size": 1}},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": filename_prefix}},
    }
    if lora:  # e.g. Qwen-Image-Edit-2511-Lightning (Apache-2.0): 8 steps, cfg 1.0
        wf["30"] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": lora,
                                                                     "strength_model": lora_strength}}
    if mode == "refine":
        if len(reference_names or []) != 1:
            raise ValueError("refine mode needs exactly one source image")
        wf["11"] = {"class_type": "LoadImage", "inputs": {"image": reference_names[0]}}
        wf["14"] = {"class_type": "ImageScale", "inputs": {
            "image": ["11", 0], "upscale_method": "lanczos", "width": width, "height": height, "crop": "center"}}
        wf["7"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["14", 0], "vae": ["3", 0]}}
    if mode in ("generate", "refine"):
        wf["5"] = {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}}
        wf["6"] = {"class_type": "CLIPTextEncode", "inputs": {"text": negative_prompt, "clip": ["2", 0]}}
        model_ref, pos_ref, neg_ref = ["4", 0], ["5", 0], ["6", 0]
    else:
        refs = reference_names or []
        if not 1 <= len(refs) <= 3:
            raise ValueError("edit mode needs 1-3 reference images")
        image_inputs: dict[str, Any] = {}
        for i, name in enumerate(refs):
            load_id, scale_id = str(11 + i), str(14 + i)
            wf[load_id] = {"class_type": "LoadImage", "inputs": {"image": name}}
            wf[scale_id] = {"class_type": "ImageScaleToTotalPixels", "inputs": {
                "image": [load_id, 0], "upscale_method": "lanczos",
                "megapixels": 1.0, "resolution_steps": 1}}
            image_inputs[f"image{i + 1}"] = [scale_id, 0]
        wf["17"] = {"class_type": "CFGNorm", "inputs": {"model": ["4", 0], "strength": 1.0}}
        if base_latent:
            if inpaint:
                raise ValueError("base_latent is an edit-mode wiring, not for inpaint")
            wf["14"] = {"class_type": "ImageScale", "inputs": {"image": ["11", 0], "upscale_method": "lanczos",
                                                               "width": width, "height": height, "crop": "disabled"}}
            wf["5"] = {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {
                "clip": ["2", 0], "prompt": prompt, **image_inputs}}
            cond: list[Any] = ["5", 0]
            for i in range(len(refs)):
                enc, ref = str(40 + i), str(50 + i)
                wf[enc] = {"class_type": "VAEEncode", "inputs": {"pixels": [str(14 + i), 0], "vae": ["3", 0]}}
                wf[ref] = {"class_type": "ReferenceLatent", "inputs": {"conditioning": cond, "latent": [enc, 0]}}
                cond = [ref, 0]
            wf["7"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["14", 0], "vae": ["3", 0]}}
            wf["18"] = {"class_type": "FluxKontextMultiReferenceLatentMethod", "inputs": {
                "conditioning": cond, "reference_latents_method": "index_timestep_zero"}}
            wf["19"] = {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["18", 0]}}
        else:
            for node, text in (("5", prompt), ("6", negative_prompt)):
                wf[node] = {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {
                    "clip": ["2", 0], "vae": ["3", 0], "prompt": text, **image_inputs}}
            wf["18"] = {"class_type": "FluxKontextMultiReferenceLatentMethod", "inputs": {
                "conditioning": ["5", 0], "reference_latents_method": "index_timestep_zero"}}
            wf["19"] = {"class_type": "FluxKontextMultiReferenceLatentMethod", "inputs": {
                "conditioning": ["6", 0], "reference_latents_method": "index_timestep_zero"}}
        model_ref, pos_ref, neg_ref = ["17", 0], ["18", 0], ["19", 0]
    if inpaint:
        if not mask_name:
            raise ValueError("inpaint needs a mask")
        wf["21"] = {"class_type": "ImageScale", "inputs": {"image": ["11", 0], "upscale_method": "lanczos",
                                                           "width": width, "height": height, "crop": "disabled"}}
        wf["22"] = {"class_type": "LoadImage", "inputs": {"image": mask_name}}
        wf["23"] = {"class_type": "ImageScale", "inputs": {"image": ["22", 0], "upscale_method": "bilinear",
                                                           "width": width, "height": height, "crop": "disabled"}}
        wf["24"] = {"class_type": "ImageToMask", "inputs": {"image": ["23", 0], "channel": "red"}}
        wf["25"] = {"class_type": "FeatherMask", "inputs": {"mask": ["24", 0], "left": feather, "top": feather,
                                                            "right": feather, "bottom": feather}}
        wf["26"] = {"class_type": "VAEEncode", "inputs": {"pixels": ["21", 0], "vae": ["3", 0]}}
        wf["7"] = {"class_type": "SetLatentNoiseMask", "inputs": {"samples": ["26", 0], "mask": ["24", 0]}}
        wf["27"] = {"class_type": "ImageCompositeMasked", "inputs": {"destination": ["21", 0], "source": ["9", 0],
                                                                     "x": 0, "y": 0, "resize_source": False,
                                                                     "mask": ["25", 0]}}
        wf["10"]["inputs"]["images"] = ["27", 0]
    wf["8"] = {"class_type": "KSampler", "inputs": {
        "model": model_ref, "positive": pos_ref, "negative": neg_ref,
        "latent_image": ["7", 0], "seed": seed, "steps": steps, "cfg": cfg,
        "sampler_name": "euler", "scheduler": "simple", "denoise": denoise}}
    return wf


class ComfyUIQwenImage(BaseTool):
    name = "comfyui_qwen_image"
    version = "0.1.0"
    tier = ToolTier.GENERATE
    capability = "image_generation"
    provider = "comfyui"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.SEEDED
    runtime = ToolRuntime.LOCAL_GPU
    dependencies = []
    setup_offer = COMFYUI_SETUP_OFFER
    agent_skills = []
    capabilities = ["text_to_image", "image_edit", "reference_conditioned_generation"]
    supports = {
        "image_edit": True,
        "reference_images": True,
        "max_reference_images": 3,
        "seed": True,
        "offline": True,
        "commercial_license": True,
    }
    install_instructions = (
        "Run a ComfyUI server (>= 0.4 with Qwen nodes) and set COMFYUI_SERVER_URL "
        "(e.g. http://127.0.0.1:8188). Put these files in ComfyUI/models/: "
        + "; ".join(f"{m['folder']}/{m['name']} <- {m['url']}" for m in MODEL_STACK.values())
    )
    best_for = [
        "free local photoreal stills and character references (commercial-safe licenses)",
        "identity-consistent turnarounds/expressions/costumes from a master reference",
    ]
    not_good_for = ["exact text rendering", "fast batch drafts (~1-3 min per image on 16 GB VRAM)"]
    resource_profile = ResourceProfile(cpu_cores=4, ram_mb=32000, vram_mb=16000, disk_mb=52000,
                                       network_required=False)
    retry_policy = RetryPolicy(max_retries=0)
    idempotency_key_fields = ["mode", "prompt", "negative_prompt", "reference_images",
                              "width", "height", "steps", "cfg", "seed", "base_latent"]
    side_effects = ["writes image file to output_path", "writes <output_path>.json provenance sidecar",
                    "uploads reference images to the ComfyUI input folder"]
    user_visible_verification = ["Inspect the image; compare face/hair/proportions against references"]

    input_schema = {
        "type": "object",
        "required": ["prompt", "output_path"],
        "properties": {
            "mode": {"type": "string", "enum": ["generate", "edit", "refine", "inpaint"],
                     "description": "generate = Qwen-Image-2512; edit = Qwen-Image-Edit-2511 with references; refine = hi-res detail pass on one image; inpaint = edit only inside mask_image (image1 = base frame), outside pixels kept"},
            "mask_image": {"type": "string", "description": "inpaint: PNG, white = region to regenerate (same aspect as image1)"},
            "feather": {"type": "integer", "minimum": 0, "maximum": 64, "description": "inpaint: composite feather in px (default 12)"},
            "lora": {"type": "string", "description": "LoRA file in ComfyUI/models/loras, e.g. the Lightning 8-step LoRA (use steps 8, cfg 1.0)"},
            "lora_strength": {"type": "number", "minimum": 0, "maximum": 2},
            "base_latent": {"type": "boolean", "default": False,
                            "description": "edit: encode image1 at the output size as start latent + ReferenceLatent (official 2511 wiring; keeps the base image's framing); image1 must have the output's aspect ratio; the negative prompt is not used (zeroed positive)"},
            "denoise": {"type": "number", "minimum": 0.05, "maximum": 1.0,
                        "description": "refine (default 0.35), inpaint (default 1.0; ~0.4 = seam blending) or edit with base_latent (default 1.0; below 1 the sampling starts from the noised image1, so its layout is kept): lower keeps more of the source"},
            "prompt": {"type": "string", "minLength": 1},
            "negative_prompt": {"type": "string"},
            "reference_images": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3,
                                 "description": "Local image paths (edit mode). image1 is the identity anchor."},
            "width": {"type": "integer", "minimum": 256, "maximum": 4096, "multipleOf": 16, "default": 1024},
            "height": {"type": "integer", "minimum": 256, "maximum": 4096, "multipleOf": 16, "default": 1024},
            "steps": {"type": "integer", "minimum": 1, "maximum": 100},
            "cfg": {"type": "number", "minimum": 1.0, "maximum": 10.0},
            "shift": {"type": "number", "minimum": 0.5, "maximum": 10.0},
            "seed": {"type": "integer", "minimum": 0, "description": "Random (and recorded) if omitted"},
            "output_path": {"type": "string"},
            "timeout_s": {"type": "integer", "default": 1200},
        },
    }

    def __init__(self) -> None:
        super().__init__()
        from lib.comfyui_client import ConfiguredComfyUIClient   # env > production_settings.yaml comfyui.url
        self._client = ConfiguredComfyUIClient(capability="image")

    def get_status(self) -> ToolStatus:
        if not self._client.is_available():
            return ToolStatus.UNAVAILABLE
        try:
            _, missing = self._client.check_models([m["name"] for m in MODEL_STACK.values()])
        except Exception:
            return ToolStatus.DEGRADED
        if not missing:
            return ToolStatus.AVAILABLE
        # t2i alone works without the edit model, and vice versa
        stacks = ({"t2i_unet", "text_encoder", "vae"}, {"edit_unet", "text_encoder", "vae"})
        have = {k for k, m in MODEL_STACK.items() if m["name"] not in missing}
        return ToolStatus.DEGRADED if any(s <= have for s in stacks) else ToolStatus.UNAVAILABLE

    def estimate_cost(self, inputs: dict[str, Any]) -> float:
        return 0.0

    def estimate_runtime(self, inputs: dict[str, Any]) -> float:
        mode = inputs.get("mode", "edit" if inputs.get("reference_images") else "generate")
        steps = inputs.get("steps", DEFAULTS["edit" if mode == "inpaint" else mode]["steps"])
        return 30.0 + steps * 2.5

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        from jsonschema import ValidationError, validate

        try:
            validate(inputs, self.input_schema)
        except ValidationError as exc:
            return ToolResult(success=False, error=f"Invalid input: {exc.message}")
        refs = [Path(p) for p in inputs.get("reference_images", [])]
        mode = inputs.get("mode", "edit" if refs else "generate")
        if mode == "generate" and refs:
            return ToolResult(success=False, error="generate mode accepts no reference_images")
        if mode == "inpaint" and not (inputs.get("mask_image") and Path(inputs["mask_image"]).is_file()):
            return ToolResult(success=False, error="inpaint mode requires an existing mask_image")
        if mode in ("edit", "refine", "inpaint") and not refs:
            return ToolResult(success=False, error=f"{mode} mode requires reference_images")
        if mode == "refine" and len(refs) != 1:
            return ToolResult(success=False, error="refine mode takes exactly one reference image")
        for p in refs:
            if not p.is_file():
                return ToolResult(success=False, error=f"Reference image not found: {p}")
        base_latent = bool(inputs.get("base_latent"))
        if base_latent:
            if mode != "edit":
                return ToolResult(success=False, error="base_latent works in edit mode only")
            from PIL import Image
            with Image.open(refs[0]) as im:
                w0, h0 = im.size
            want = inputs.get("width", 1024) / inputs.get("height", 1024)
            if abs(w0 / h0 - want) > 0.01 * want:
                return ToolResult(success=False, error=(
                    f"base_latent: image1 is {w0}x{h0}, not the output's aspect ratio; nothing is cropped"))
        elif mode == "edit" and inputs.get("denoise") is not None:
            return ToolResult(success=False, error=(
                "denoise in edit mode needs base_latent: without it the start latent is empty, not the base image"))
        if not self._client.is_available():
            return ToolResult(success=False, error=self._client.unavailable_reason())
        needed = ["edit_unet" if mode in ("edit", "inpaint") else "t2i_unet", "text_encoder", "vae"]
        _, missing = self._client.check_models([MODEL_STACK[k]["name"] for k in needed])
        if missing:
            return ToolResult(success=False, error=(
                "ComfyUI is missing models: " + ", ".join(missing) + ". " + self.install_instructions))

        d = DEFAULTS["edit" if mode == "inpaint" else mode]
        params = {
            "width": inputs.get("width", 1024), "height": inputs.get("height", 1024),
            "steps": inputs.get("steps", d["steps"]), "cfg": inputs.get("cfg", d["cfg"]),
            "shift": inputs.get("shift", d["shift"]),
            "seed": inputs["seed"] if "seed" in inputs else ComfyUIClient.random_seed(),
        }
        if mode == "refine":
            params["denoise"] = inputs.get("denoise", d["denoise"])
        elif mode == "inpaint" and inputs.get("denoise"):
            params["denoise"] = inputs["denoise"]          # < 1: keep the masked area's structure, only blend it
        elif base_latent and inputs.get("denoise") is not None:
            params["denoise"] = inputs["denoise"]          # < 1: start from the noised base image, keep its layout
        negative = inputs.get("negative_prompt", DEFAULT_NEGATIVE)
        output_path = Path(inputs["output_path"])
        start = time.time()
        try:
            uploaded = [self._client.upload_image(p, f"om_ref_{int(start)}_{i}_{p.name}")
                        for i, p in enumerate(refs)]
            extra: dict[str, Any] = {"base_latent": True} if base_latent else {}
            if inputs.get("lora"):
                extra.update(lora=inputs["lora"], lora_strength=inputs.get("lora_strength", 1.0))
            if mode == "inpaint":
                extra |= {"mask_name": self._client.upload_image(Path(inputs["mask_image"]),
                                                                f"om_mask_{int(start)}_{Path(inputs['mask_image']).name}"),
                         "feather": inputs.get("feather", 12)}
            workflow = build_workflow(mode, prompt=inputs["prompt"], negative_prompt=negative,
                                      reference_names=uploaded, filename_prefix=output_path.stem,
                                      **params, **extra)
            paths = self._client.generate(workflow, output_node="10", dest=output_path,
                                          timeout=inputs.get("timeout_s", 1200))
        except (ComfyUIError, ValueError) as exc:
            return ToolResult(success=False, error=str(exc))
        except Exception as exc:  # network / IO
            return ToolResult(success=False, error=f"ComfyUI Qwen generation failed: {exc}")

        unet_key = needed[0]
        provenance = {
            "tool": self.name, "tool_version": self.version, "provider": "comfyui (local)",
            "mode": mode, "model": MODEL_IDS["edit" if mode == "inpaint" else mode],
            "mask_image": str(Path(inputs["mask_image"]).resolve()) if mode == "inpaint" else None,
            "lora": inputs.get("lora"), "lora_strength": inputs.get("lora_strength") if inputs.get("lora") else None,
            "model_files": {k: MODEL_STACK[k]["name"] for k in needed},
            "model_license": MODEL_STACK[unet_key]["license"],
            "prompt": inputs["prompt"], "negative_prompt": None if base_latent else negative,
            "base_latent": base_latent,
            "reference_images": [str(p.resolve()) for p in refs],
            "sampler": "euler", "scheduler": "simple", **params,
            "workflow_hash": workflow_hash(workflow), "workflow": workflow,
            "comfy_timing": self._client.last_timing,
            "server_url": self._client.server_url,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "cost_usd": 0.0,
        }
        sidecar = output_path.with_suffix(output_path.suffix + ".json")
        sidecar.write_text(json.dumps(provenance, indent=2, ensure_ascii=False), encoding="utf-8")
        return ToolResult(
            success=True,
            data={"output": str(paths[0]), "provenance_path": str(sidecar), "provenance": provenance,
                  "provider": "comfyui", "model": MODEL_IDS["edit" if mode == "inpaint" else mode]},
            artifacts=[str(p) for p in paths] + [str(sidecar)],
            cost_usd=0.0,
            duration_seconds=round(time.time() - start, 2),
            seed=params["seed"],
            model=MODEL_IDS["edit" if mode == "inpaint" else mode],
        )
