import pytest

from lib.asset_registry import AssetRegistry, OwnerApproval, RegistryError, contact_sheet, make_asset_id


@pytest.fixture
def reg(tmp_path):
    return AssetRegistry(tmp_path / "registry.json", season=1)


@pytest.fixture
def img(tmp_path):
    from PIL import Image

    p = tmp_path / "a.png"
    Image.new("RGB", (64, 96), (200, 100, 50)).save(p)
    return p


def test_asset_id_format():
    assert make_asset_id(1, "character", "anna", "master_portrait") == "s01-character-anna-master_portrait-v01"
    with pytest.raises(RegistryError):
        make_asset_id(1, "monster", "anna", "x")


def test_register_defaults_unknown_fields_to_none(reg, img):
    with reg.transaction():
        rec = reg.register("s01-character-anna-test-v01", category="character",
                           character_or_location="anna", description="t", file_path=str(img))
        assert rec["status"] == "DRAFT" and rec["seed"] is None and rec["generation_cost_usd"] is None
        with pytest.raises(RegistryError):
            reg.register("s01-character-anna-test-v01", category="character",
                         character_or_location="anna", description="dup")


def test_agent_cannot_approve_without_owner(reg, img):
    aid = "s01-character-anna-test-v01"
    with reg.transaction():
        reg.register(aid, category="character", character_or_location="anna", description="t", file_path=str(img))
        reg.set_status(aid, "REVIEW")
        with pytest.raises(RegistryError):
            reg.set_status(aid, "APPROVED")
        with pytest.raises(RegistryError):
            OwnerApproval(approved_by="owner", statement=" ")
        rec = reg.set_status(aid, "APPROVED", owner_approval=OwnerApproval("owner", "approved anna"))
        assert rec["approved_at"] and rec["history"][-1]["statement"] == "approved anna"
        with pytest.raises(RegistryError):
            reg.update(aid, seed=5)
        reg.set_status(aid, "LOCKED", owner_approval=OwnerApproval("owner", "lock it"))
        with pytest.raises(RegistryError):
            reg.update(aid, notes="x")


def test_cannot_skip_review(reg, img):
    aid = "s01-prop-truck-front-v01"
    with reg.transaction():
        reg.register(aid, category="prop", character_or_location="truck", description="t", file_path=str(img))
        with pytest.raises(RegistryError):
            reg.set_status(aid, "APPROVED", owner_approval=OwnerApproval("owner", "ok"))


def test_roundtrip_and_contact_sheet(reg, img, tmp_path):
    with reg.transaction():
        reg.register("s01-style-a-frame-v01", category="style", character_or_location="a", description="t",
                     file_path=str(img), generation_cost_usd=0.0)
    again = AssetRegistry(reg.path, season=1)
    assert again.summary() == {"style": {"DRAFT": 1}} and again.total_cost() == 0.0
    with pytest.raises(RegistryError):
        AssetRegistry(reg.path, season=2)
    out = contact_sheet([(str(img), "A\nseed 1"), (str(img), "B")], tmp_path / "s.png", title="T")
    assert out.is_file()


def test_reference_jobs_registers_and_resolves_master(tmp_path, img):
    import json
    from types import SimpleNamespace

    from lib.reference_jobs import run

    calls = []

    class FakeTool:
        def execute(self, inputs):
            calls.append(inputs)
            out = inputs["output_path"]
            import shutil
            shutil.copy(img, out)
            prov = {"model": "m", "provider": "local", "model_files": {"u": "x"}, "seed": inputs["seed"],
                    "created_at": "2026-11-10T00:00:00+00:00", "sampler": "euler", "scheduler": "simple",
                    "workflow_hash": "h", "negative_prompt": "n", "steps": 1, "cfg": 4.0, "shift": 3.1,
                    "width": 64, "height": 64, **{k: inputs.get(k) for k in ("mode", "prompt")}}
            return SimpleNamespace(success=True, data={"output": out, "provenance": prov,
                                                       "provenance_path": out + ".json"},
                                   cost_usd=0.0, duration_seconds=1.0, error=None)

    jobs = {"defaults": {"category": "character", "subject": "anna", "description": "d"},
            "jobs": [{"asset_id": "s01-character-anna-master-v01", "prompt": "p", "seed": 1,
                      "output_path": str(tmp_path / "m.png")},
                     {"asset_id": "s01-character-anna-side-v01", "prompt": "q", "seed": 2,
                      "reference_asset_ids": ["s01-character-anna-master-v01"],
                      "output_path": str(tmp_path / "s.png")}]}
    jp = tmp_path / "jobs.json"
    jp.write_text(json.dumps(jobs))
    rp = tmp_path / "reg.json"
    rep = run(jp, rp, 1, tool=FakeTool())
    assert [r["result"] for r in rep] == ["generated", "generated"]
    assert calls[1]["mode"] == "edit" and calls[1]["reference_images"] == [str(tmp_path / "m.png")]
    assert [r["result"] for r in run(jp, rp, 1, tool=FakeTool())] == ["skipped (already registered)"] * 2


def test_review_index_links_relative(reg, img, tmp_path):
    from lib.asset_registry import review_index

    with reg.transaction():
        reg.register("s01-prop-truck-front-v01", category="prop", character_or_location="truck",
                     description="truck", file_path=str(img), seed=3, generation_cost_usd=0.0)
    out = review_index(reg, tmp_path / "review" / "index.md", title="Props",
                       contact_sheets=[(str(img), "Sheet")])
    text = out.read_text()
    assert "](../a.png)" in text and "`s01-prop-truck-front-v01`" in text and "| 3 |" in text


def test_transaction_reloads_so_concurrent_writers_do_not_clobber(tmp_path, img):
    p = tmp_path / "reg.json"
    a, b = AssetRegistry(p, 1), AssetRegistry(p, 1)  # two processes, both loaded empty
    with a.transaction():
        a.register("s01-prop-x-front-v01", category="prop", character_or_location="x", description="x", file_path=str(img))
    with b.transaction():
        b.register("s01-prop-y-front-v01", category="prop", character_or_location="y", description="y", file_path=str(img))
    assert set(AssetRegistry(p, 1).assets) == {"s01-prop-x-front-v01", "s01-prop-y-front-v01"}


def test_reconcile_registers_orphan_files(tmp_path, img):
    import json, shutil
    from lib.reference_jobs import reconcile
    out = tmp_path / "o.png"; shutil.copy(img, out)
    (tmp_path / "o.png.json").write_text(json.dumps({"model": "m", "provider": "p", "seed": 5, "created_at": "t", "cost_usd": 0.0}))
    (tmp_path / "jobs.json").write_text(json.dumps({"jobs": [{"asset_id": "s01-prop-z-front-v01", "category": "prop", "subject": "z",
        "description": "d", "prompt": "p", "seed": 5, "output_path": str(out)}]}))
    assert reconcile(tmp_path, tmp_path / "reg.json", 1) == ["s01-prop-z-front-v01"]
    assert reconcile(tmp_path, tmp_path / "reg.json", 1) == []


def test_mutation_outside_a_transaction_is_refused_not_silently_lost(reg, img):
    aid = "s01-prop-truck-front-v01"
    with pytest.raises(RegistryError, match="transaction"):
        reg.register(aid, category="prop", character_or_location="truck", description="t", file_path=str(img))
    with reg.transaction():
        reg.register(aid, category="prop", character_or_location="truck", description="t", file_path=str(img))
    for call in (lambda: reg.set_status(aid, "REVIEW"), lambda: reg.update(aid, notes="x")):
        with pytest.raises(RegistryError, match="transaction"):
            call()
    with reg.transaction():
        reg.set_status(aid, "REVIEW", note="n")
    assert AssetRegistry(reg.path, season=1).get(aid)["status"] == "REVIEW"      # it reached the file
    with pytest.raises(RuntimeError):
        with reg.transaction():
            reg.set_status(aid, "REJECTED")
            raise RuntimeError("abort")
    assert AssetRegistry(reg.path, season=1).get(aid)["status"] == "REVIEW"      # an aborted transaction is not saved
    with pytest.raises(RegistryError, match="transaction"):                     # and the guard is back on
        reg.set_status(aid, "REJECTED")


def test_aborted_transaction_leaves_memory_as_the_file_and_nesting_joins(reg, img):
    aid = "s01-prop-truck-front-v01"
    with reg.transaction():
        reg.register(aid, category="prop", character_or_location="truck", description="t", file_path=str(img))
    with pytest.raises(RuntimeError):
        with reg.transaction():
            reg.set_status(aid, "REVIEW")
            raise RuntimeError("abort")
    assert reg.get(aid)["status"] == "DRAFT"                       # memory reloaded, not the aborted change
    with reg.transaction():
        with reg.transaction():                                    # nested: joins, no deadlock
            reg.set_status(aid, "REVIEW")
        reg.set_status(aid, "REJECTED", note="still inside the outer transaction")
    assert AssetRegistry(reg.path, season=1).get(aid)["status"] == "REJECTED"
