"""Graph-building and input-contract tests for comfyui_qwen_image (no server needed)."""

import pytest

from tools.graphics.comfyui_qwen_image import MODEL_STACK, ComfyUIQwenImage, build_workflow

BASE = dict(prompt="p", negative_prompt="n", width=832, height=1248, seed=7, steps=4, cfg=4.0, shift=3.1)


def _edges_resolve(wf):
    for node_id, node in wf.items():
        for value in node["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[1], int):
                assert value[0] in wf, f"node {node_id} points at missing node {value[0]}"


def test_generate_graph_uses_t2i_model_and_plain_encoders():
    wf = build_workflow("generate", **BASE)
    _edges_resolve(wf)
    assert wf["1"]["inputs"]["unet_name"] == MODEL_STACK["t2i_unet"]["name"]
    assert wf["5"]["class_type"] == "CLIPTextEncode"
    assert wf["8"]["inputs"]["seed"] == 7 and wf["10"]["class_type"] == "SaveImage"
    assert wf["7"]["inputs"]["width"] == 832


def test_edit_graph_wires_every_reference_into_both_encoders():
    wf = build_workflow("edit", reference_names=["a.png", "b.png"], **BASE)
    _edges_resolve(wf)
    assert wf["1"]["inputs"]["unet_name"] == MODEL_STACK["edit_unet"]["name"]
    for node in ("5", "6"):
        enc = wf[node]
        assert enc["class_type"] == "TextEncodeQwenImageEditPlus"
        assert enc["inputs"]["image1"] == ["14", 0] and enc["inputs"]["image2"] == ["15", 0]
        assert "image3" not in enc["inputs"]
    assert wf["8"]["inputs"]["positive"] == ["18", 0]
    assert wf["18"]["inputs"]["reference_latents_method"] == "index_timestep_zero"


@pytest.mark.parametrize("refs", [[], ["a", "b", "c", "d"]])
def test_edit_graph_rejects_bad_reference_counts(refs):
    with pytest.raises(ValueError):
        build_workflow("edit", reference_names=refs, **BASE)


def test_execute_rejects_mode_reference_mismatch(tmp_path):
    tool = ComfyUIQwenImage()
    res = tool.execute({"mode": "edit", "prompt": "x", "output_path": str(tmp_path / "o.png")})
    assert not res.success and "reference_images" in res.error


def test_refine_graph_upscales_and_partially_denoises():
    wf = build_workflow("refine", reference_names=["src.png"], denoise=0.35,
                        **{**BASE, "width": 2688, "height": 1536})
    _edges_resolve(wf)
    assert wf["1"]["inputs"]["unet_name"] == MODEL_STACK["t2i_unet"]["name"]
    assert wf["14"]["class_type"] == "ImageScale" and wf["14"]["inputs"]["width"] == 2688
    assert wf["7"]["class_type"] == "VAEEncode"
    assert wf["8"]["inputs"]["denoise"] == 0.35 and wf["8"]["inputs"]["latent_image"] == ["7", 0]
    with pytest.raises(ValueError):
        build_workflow("refine", reference_names=["a", "b"], **BASE)


def test_base_latent_encodes_image1_at_output_size_as_start_and_reference():
    wf = build_workflow("edit", reference_names=["plate.png", "cast.png"], base_latent=True, **BASE)
    _edges_resolve(wf)
    assert wf["14"]["class_type"] == "ImageScale"
    assert (wf["14"]["inputs"]["width"], wf["14"]["inputs"]["height"]) == (832, 1248)
    assert wf["14"]["inputs"]["crop"] == "disabled"
    assert wf["7"]["class_type"] == "VAEEncode" and wf["7"]["inputs"]["pixels"] == ["14", 0]
    assert wf["8"]["inputs"]["latent_image"] == ["7", 0]
    assert "vae" not in wf["5"]["inputs"]                       # no 1-MP latent from the text encoder
    assert wf["50"]["inputs"] == {"conditioning": ["5", 0], "latent": ["40", 0]}
    assert wf["51"]["inputs"] == {"conditioning": ["50", 0], "latent": ["41", 0]}
    assert wf["15"]["class_type"] == "ImageScaleToTotalPixels"   # other references stay ~1 MP
    assert wf["18"]["inputs"]["conditioning"] == ["51", 0]
    assert wf["19"]["class_type"] == "ConditioningZeroOut" and wf["8"]["inputs"]["negative"] == ["19", 0]
    assert "6" not in wf


def test_base_latent_refuses_inpaint_and_a_mismatched_aspect(tmp_path):
    with pytest.raises(ValueError):
        build_workflow("inpaint", reference_names=["a.png"], mask_name="m.png", base_latent=True, **BASE)
    from PIL import Image
    Image.new("RGB", (100, 100)).save(tmp_path / "sq.png")
    res = ComfyUIQwenImage().execute({"mode": "edit", "prompt": "x", "base_latent": True, "width": 1664,
                                      "height": 928, "reference_images": [str(tmp_path / "sq.png")],
                                      "output_path": str(tmp_path / "o.png")})
    assert not res.success and "aspect" in res.error


def test_edit_denoise_needs_base_latent_and_reaches_the_sampler(tmp_path, monkeypatch):
    from PIL import Image
    Image.new("RGB", (1664, 928)).save(tmp_path / "plate.png")
    common = {"mode": "edit", "prompt": "x", "width": 1664, "height": 928, "denoise": 0.8,
              "reference_images": [str(tmp_path / "plate.png")], "output_path": str(tmp_path / "o.png")}
    res = ComfyUIQwenImage().execute(common)
    assert not res.success and "base_latent" in res.error
    seen = {}
    import tools.graphics.comfyui_qwen_image as mod
    monkeypatch.setattr(mod, "build_workflow", lambda *a, **k: seen.update(k) or (_ for _ in ()).throw(ValueError("stop")))
    tool = ComfyUIQwenImage()
    monkeypatch.setattr(tool._client, "is_available", lambda: True)
    monkeypatch.setattr(tool._client, "check_models", lambda names: (names, []))
    monkeypatch.setattr(tool._client, "upload_image", lambda p, name: name)
    tool.execute({**common, "base_latent": True})
    assert seen["denoise"] == 0.8 and seen["base_latent"] is True
