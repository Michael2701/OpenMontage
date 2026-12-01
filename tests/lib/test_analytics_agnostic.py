"""Project-agnostic analytics: the default adapter, the adapter protocol, signed budgets from production control,
and migration 0008. Synthetic fixtures only."""
from __future__ import annotations

import json
import shutil
import sqlite3
import warnings
from pathlib import Path

import pytest

from lib.prod_analytics import adapter, api, attrib, budget, control, db, series_root, sync
from lib.prod_analytics.sources import pipeline
from tests.lib.analytics_support import reserve, signed_series

JOB = {"shot_id": "u01-003A", "attempt": "1", "command": "image_to_video", "model": "kling-video-v2_5",
       "arguments": {"duration": "10", "resolution": "720p"}, "generationId": "GENAAAA1111",
       "creditsConsumed": "30", "state": "downloaded", "last_status": "COMPLETED",
       "submitted_at": "2026-11-13T10:00:00+00:00", "finished_at": "2026-11-13T10:02:30+00:00"}


@pytest.fixture(autouse=True)
def _isolated_from_this_machine(tmp_path, monkeypatch):
    """No test here may depend on the machine's production_settings.yaml or its active series."""
    settings = tmp_path / "production_settings.yaml"
    settings.write_text("{}\n")
    monkeypatch.setenv("OPENMONTAGE_PRODUCTION_SETTINGS", str(settings))
    monkeypatch.setattr(series_root, "CONFIG", None)
    monkeypatch.setattr(series_root, "CONFIG_ERROR", None)
    # the test adapter itself is installed by tests/lib/conftest.py


def _series(tmp_path, monkeypatch, **cfg) -> Path:
    root = tmp_path / "film"
    (root / "analytics").mkdir(parents=True)
    monkeypatch.setattr(series_root, "CONFIG", series_root.SeriesConfig(series_dir=root, title="Film", code="film", **cfg))
    monkeypatch.setattr(series_root, "CONFIG_ERROR", None)
    monkeypatch.setattr(pipeline, "SERIES_ROOT", root)
    monkeypatch.setattr(pipeline, "ANALYTICS", root / "analytics")
    return root


# ---------------------------------------------------------------- default adapter

def test_default_adapter_syncs_a_neutral_project_into_one_unit(tmp_path, monkeypatch):
    adapter.use(None)
    root = _series(tmp_path, monkeypatch)
    (root / "shots").mkdir()
    out = root / "shots" / "a.mp4"
    out.write_bytes(b"x")
    (root / "shots" / "kling_jobs.json").write_text(json.dumps({"jobs": {"k": dict(JOB, shot_id="whatever-1", file=str(out),
                                                                                     output_path=str(out))}}))
    (root / "analytics" / "ops.jsonl").write_text(json.dumps({"key": "o1", "op_type": "audio_mix", "unit": "film",
                                                              "status": "COMPLETED"}) + "\n")
    res = sync.run(str(tmp_path / "t.db"), only=["kling", "ops", "control", "knowledge", "decisions"])
    assert not [v for v in res.values() if isinstance(v, str) and v.startswith("ERROR")], res
    con = db.connect(tmp_path / "t.db")
    units = [tuple(r) for r in con.execute("SELECT code, kind FROM unit")]
    assert units == [("film", "project")]                       # one unit per project, kind 'project'
    assert con.execute("SELECT COUNT(*) FROM attempt WHERE unit_id IS NOT NULL").fetchone()[0] == 2
    assert con.execute("SELECT shot_id FROM attempt WHERE external_id='GENAAAA1111'").fetchone()[0] is None   # no shots
    assert con.execute("SELECT code, title FROM project").fetchone()[:] == ("film", "Film")


def test_default_adapter_has_no_collectors_checks_or_extra_ledgers():
    adapter.use(None)
    assert adapter.collectors() == [] and adapter.pre_submit("kling_cli_video", {}) == []
    assert adapter.ledgers() == ["**/kling_jobs.json"] and adapter.unit_kinds() == ["project"]
    assert attrib.from_path("/nowhere/x.png").unit is None


def test_unit_kind_is_validated_against_the_adapter(tmp_path):
    con = db.connect(tmp_path / "t.db")
    db.ensure_unit(con, "u01")                                    # neutral adapter: kind 'main'
    assert con.execute("SELECT kind FROM unit").fetchone()[0] == "main"
    with pytest.raises(ValueError, match="unit_kinds"):
        db.ensure_unit(con, "weird", kind="episode")


# ---------------------------------------------------------------- the adapter protocol

def test_adapter_ledger_collector_and_pre_submit(tmp_path, monkeypatch):
    root = _series(tmp_path, monkeypatch)
    part = root / "parts" / "u01_p01"
    (part / "clips").mkdir(parents=True)
    clip = part / "clips" / "001.1_a.mp4"
    clip.write_bytes(b"x")
    # ledger found through the adapter's ledgers() glob (parts/**), not by a name the core knows
    (part / "kling_jobs.json").write_text(json.dumps({"jobs": {"k": dict(JOB, shot_id="u01-001", file=str(clip),
                                                                           output_path=str(clip))}}))
    (part / "picks.txt").write_text("clips/001.1_a.mp4\n")
    res = sync.run(str(tmp_path / "t.db"), only=["kling", "adapter:collect_picks", "acceptance"])
    assert res["kling"] == 1 and res["adapter:collect_picks"] == 1, res
    con = db.connect(tmp_path / "t.db")
    assert con.execute("SELECT status FROM attempt WHERE external_id='GENAAAA1111'").fetchone()[0] == "ACCEPTED"
    assert con.execute("SELECT u.code, u.kind FROM unit u").fetchone()[:] == ("u01", "main")
    f = adapter.pre_submit("kling_cli_video", {"prompt": "FORBIDDEN ODD"})
    assert {(x["code"], x["severity"]) for x in f} == {("T-WORD", "HIGH"), ("T-ODD", "MEDIUM")}


def test_a_malformed_finding_is_a_high_finding():
    class Bad:
        @staticmethod
        def pre_submit(tool, inputs):
            return [{"code": "X", "severity": "SEVERE"}]
    adapter.use(Bad)
    f = adapter.pre_submit("t", {})
    assert f[0]["severity"] == "HIGH" and "malformed" in f[0]["message"]


def test_adapter_is_loaded_from_the_file_series_json_names(tmp_path, monkeypatch):
    root = _series(tmp_path, monkeypatch, adapter="analytics/adapter.py")
    (root / "analytics" / "adapter.py").write_text(
        "def unit_kinds():\n    return ['reel', 'other']\n"
        "def classify(s):\n    return {'unit': 'reel-1', 'unit_kind': 'reel'} if 'reel1' in s else None\n"
        "def pre_submit(tool, inputs):\n    return [{'code': 'A', 'severity': 'LOW', 'message': 'm'}]\n")
    adapter.use(None)
    assert adapter.unit_kinds() == ["reel", "other"]
    assert attrib.from_path("/x/reel1/a.png").unit == "reel-1"
    assert adapter.pre_submit("t", {})[0]["code"] == "A"
    assert adapter.ledgers() == ["**/kling_jobs.json"]           # a missing function falls back to the default
    (root / "analytics" / "adapter.py").write_text("raise RuntimeError('broken')\n")
    adapter._loaded.clear()
    with pytest.raises(adapter.AdapterError, match="broken"):
        adapter.get()


def test_series_json_adapter_path_must_be_relative(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    (d / "series.json").write_text(json.dumps({"production_analytics": {"active": True, "adapter": "/etc/x.py"}}))
    with pytest.raises(series_root.SeriesConfigError, match="relative"):
        series_root.resolve(tmp_path, env={"OM_ANALYTICS_SERIES_DIR": str(d)})


def test_title_and_code_default_to_the_folder_name_and_can_be_set(tmp_path):
    d = tmp_path / "myfilm"
    d.mkdir()
    (d / "series.json").write_text(json.dumps({"production_analytics": {"active": True}}))
    cfg = series_root.resolve(tmp_path, env={"OM_ANALYTICS_SERIES_DIR": str(d)})
    assert (cfg.title, cfg.code, cfg.adapter) == ("myfilm", "myfilm", None)
    (d / "series.json").write_text(json.dumps({"production_analytics": {
        "active": True, "title": "My Film", "code": "mf", "adapter": "analytics/a.py", "faces": {"match_sim": 0.5}}}))
    cfg = series_root.resolve(tmp_path, env={"OM_ANALYTICS_SERIES_DIR": str(d)})
    assert (cfg.title, cfg.code, cfg.adapter, cfg.faces) == ("My Film", "mf", "analytics/a.py", {"match_sim": 0.5})


def test_old_env_names_still_work_with_a_deprecation_warning(tmp_path):
    with pytest.warns(DeprecationWarning, match="OM_ANALYTICS_SERIES_DIR"):
        assert series_root.getenv("OM_ANALYTICS_SERIES_DIR", "LEGACY_SERIES_DIR", {"LEGACY_SERIES_DIR": "/x"}) == "/x"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert series_root.getenv("OM_ANALYTICS_DB", "LEGACY_ANALYTICS_DB",
                                  {"OM_ANALYTICS_DB": "/new", "LEGACY_ANALYTICS_DB": "/old"}) == "/new"


def test_series_json_schema_accepts_the_new_keys():
    import jsonschema
    schema = json.loads((Path(__file__).resolve().parents[2] / "schemas/series/series.schema.json").read_text())
    pa = schema["properties"]["production_analytics"]
    jsonschema.validate({"active": True, "title": "T", "code": "c", "adapter": "analytics/adapter.py",
                         "faces": {"match_sim": 0.4}}, pa)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"active": True, "nope": 1}, pa)


# ---------------------------------------------------------------- budgets: signed delegations + control store

def test_budgets_come_from_signed_delegations_and_spend_from_control_db(tmp_path, monkeypatch):
    proj = signed_series(tmp_path, monkeypatch, budgets=[
        {"unit": "kling_credits", "limit": 100, "operations": ["generation.video.submit"]},
        {"unit": "elevenlabs_chars", "limit": 5000}])
    reserve(proj, "del-1", 30)
    reserve(proj, "del-1", 40, state="failed")                   # a failed submit still consumed its estimate
    reserve(proj, "del-1", 99, state="released")                 # released: nothing consumed
    reserve(proj, "del-1", 20, operation="generation.image.submit")   # not this budget's operation
    reserve(proj, "del-1", 700, resource="elevenlabs_chars", operation="generation.audio.voice")
    con = db.connect()
    assert control.collect(con) > 0
    st = {s.resource: s for s in budget.status(con)}
    assert (st["kling_credits"].limit, st["kling_credits"].spent, st["kling_credits"].remaining) == (100, 70, 30)
    assert (st["elevenlabs_chars"].spent, st["elevenlabs_chars"].remaining) == (700, 4300)
    assert budget.status(con, "u01")[0].scope == "del-1"          # u01 is covered by the pattern u01_p01/*
    assert budget.status(con, "u02") == []
    assert budget.check("u01", "kling_credits", 30, con=con)[0]
    ok, msg = budget.check("u01", "kling_credits", 31, con=con)
    assert not ok and "remaining 30" in msg
    ok, msg = budget.check("u02", "kling_credits", 1, con=con)
    assert not ok and "no signed delegation" in msg
    assert budget.check("u01", "kling_credits", 5, operation="generation.image.submit", con=con)[0] is False


def test_unsigned_expired_and_revoked_delegations_give_no_budget(tmp_path, monkeypatch):
    from tests.lib.production_control.fakes import t
    proj = signed_series(tmp_path, monkeypatch)
    proj.delegate("old", expires_at=t(-0.5), issued_at=t(-3))
    proj.delegate("gone", scope={"units": ["u01_p01/*"]})
    proj.sign("revocation", {"id": "rev-1", "revokes": ["gone"]})
    bad = proj.delegate("forged", budget={"unit": "kling_credits", "limit": 9999})
    Path(str(bad) + ".sig").write_text("not a signature")
    con = db.connect()
    control.collect(con)
    states = {r["delegation_id"]: r["state"] for r in con.execute("SELECT * FROM delegation_budget")}
    assert states == {"del-1": "active", "old": "expired", "gone": "revoked"}      # the forged one is not even read
    assert [s.scope for s in budget.status(con)] == ["del-1"]


def test_a_project_without_fcc_has_no_budgets_but_its_spend_is_counted(tmp_path, monkeypatch):
    adapter.use(None)
    root = _series(tmp_path, monkeypatch)
    con = db.connect(tmp_path / "t.db")
    assert control.collect(con) == 0 and budget.status(con) == []
    ok, msg = budget.check("film", "kling_credits", 1, con=con)
    assert not ok and "no signed delegation" in msg
    uid = db.ensure_unit(con, "film")
    att = db.upsert_attempt(con, "x", provider="p", op_type="other", status="COMPLETED", source="t", unit_id=uid)
    db.set_charge(con, att, "new_provider_units", 5, "actual")    # a resource the schema never listed
    assert con.execute("SELECT amount FROM charge WHERE resource='new_provider_units'").fetchone()[0] == 5
    assert api.budgets_view(con)["unbudgeted_units"] == ["film"]


def test_an_unreadable_control_store_keeps_the_last_spend_copy_but_no_budget(tmp_path, monkeypatch):
    proj = signed_series(tmp_path, monkeypatch)
    reserve(proj, "del-1", 10)
    con = db.connect()
    control.collect(con)
    (proj.root / ".fcc/instrument/control.db").write_bytes(b"garbage")
    with pytest.raises(control.ControlStoreError):
        control.collect(con)
    assert con.execute("SELECT COUNT(*) FROM control_reservation").fetchone()[0] == 1   # the last spend copy is kept


def test_meta_has_title_locale_active_unit_and_resources(tmp_path, monkeypatch):
    _series(tmp_path, monkeypatch)
    con = db.connect(tmp_path / "t.db")
    uid = db.ensure_unit(con, "u01")
    att = db.upsert_attempt(con, "x", provider="p", op_type="other", status="COMPLETED", source="t", unit_id=uid)
    db.set_charge(con, att, "usd", 1, "actual")
    m = api.meta(con)
    assert (m["title"], m["locale"], m["active_unit"], m["resources"]) == ("Film", "en", "u01", ["usd"])
    assert [u["code"] for u in m["units"]] == ["u01"] and "seasons" in m and "updated_at" in m


# ---------------------------------------------------------------- migration 0008

def test_migration_0008_keeps_the_data_of_a_pre_0008_database(tmp_path, monkeypatch):
    old = tmp_path / "migrations_old"
    old.mkdir()
    for f in sorted(db.MIGRATIONS.glob("*.sql")):
        if f.name < "0008":
            shutil.copy(f, old / f.name)
    monkeypatch.setattr(db, "MIGRATIONS", old)
    p = tmp_path / "pre.db"
    con = db.connect(p)
    assert con.execute("SELECT name FROM schema_migrations ORDER BY name DESC").fetchone()[0].startswith("0007")
    pid = db.ensure_project(con, "old", "Old")
    sid = db.ensure_season(con, 1, "old")
    con.execute("INSERT INTO unit(season_id, code, kind) VALUES (?, 's01e01', 'episode')", (sid,))
    uid = con.execute("SELECT id FROM unit").fetchone()[0]
    con.execute("INSERT INTO shot(unit_id, code) VALUES (?, '003')", (uid,))
    att = db.upsert_attempt(con, "k:1", provider="kling", op_type="video", status="COMPLETED", source="t", unit_id=uid)
    db.set_charge(con, att, "kling_credits", 30, "actual", note="n")
    with pytest.raises(sqlite3.IntegrityError):                   # before: the CHECKs are there
        con.execute("INSERT INTO unit(season_id, code, kind) VALUES (?, 'x', 'reel')", (sid,))
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO charge VALUES (?, 'higgsfield_credits', 1, 'actual', NULL, NULL)", (att,))
    con.close()
    shutil.copy(p, tmp_path / "pre_copy.db")
    monkeypatch.undo()
    con = db.connect(tmp_path / "pre_copy.db")                   # the real migration set, on the copy
    assert "0008_agnostic.sql" in {r[0] for r in con.execute("SELECT name FROM schema_migrations")}
    assert con.execute("SELECT code, kind FROM unit").fetchall()[0][:] == ("s01e01", "episode")   # data kept
    assert con.execute("SELECT code FROM shot").fetchone()[0] == "003"                              # FK children kept
    assert con.execute("SELECT resource, amount, note FROM charge").fetchone()[:] == ("kling_credits", 30, "n")
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.execute("INSERT INTO unit(season_id, code, kind) VALUES (?, 'x', 'reel')", (sid,))          # now free text
    con.execute("INSERT INTO charge VALUES (?, 'higgsfield_credits', 1, 'actual', NULL, NULL)", (att,))
    assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert {"delegation_budget", "control_reservation"} <= {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    assert db.migrate(con) == []                                  # idempotent
    assert pid


# ---------------------------------------------------------------- fail-closed paths and sync names

def test_adapter_get_fails_closed_when_the_series_config_is_in_error(monkeypatch):
    adapter.use(None)
    monkeypatch.setattr(series_root, "CONFIG_ERROR", series_root.SeriesConfigError("two active series"))
    with pytest.raises(adapter.AdapterError, match="two active series"):
        adapter.pre_submit("kling_cli_video", {})
    monkeypatch.setattr(series_root, "CONFIG_ERROR", None)
    monkeypatch.setattr(series_root, "CONFIG", None)
    assert adapter.pre_submit("kling_cli_video", {}) == []           # no series and no error: the default adapter


def test_an_unreadable_control_store_trusts_no_delegation(tmp_path, monkeypatch):
    proj = signed_series(tmp_path, monkeypatch)
    reserve(proj, "del-1", 1)
    con = db.connect()
    control.collect(con)
    assert budget.check("u01", "kling_credits", 1, con=con)[0]
    (proj.root / ".fcc/instrument/control.db").write_bytes(b"garbage")
    with pytest.raises(control.ControlStoreError):
        control.collect(con)
    assert con.execute("SELECT COUNT(*) FROM delegation_budget").fetchone()[0] == 0
    ok, msg = budget.check("u01", "kling_credits", 1, con=con)
    assert not ok and "cannot be read" in msg


def test_standalone_refusal_only_for_a_controlled_series(tmp_path, monkeypatch):
    signed_series(tmp_path, monkeypatch)
    assert "controlled project" in budget.standalone_refusal()
    adapter.use(None)
    monkeypatch.setattr(series_root, "CONFIG", series_root.SeriesConfig(series_dir=tmp_path, title="x", code="x"))
    assert budget.standalone_refusal() is None


def test_sync_rejects_unknown_collector_names(tmp_path, monkeypatch):
    _series(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="kling_ledger.*removed"):
        sync.run(str(tmp_path / "t.db"), only=["kling_ledger"])
    with pytest.raises(ValueError, match="valid:"):
        sync.run(str(tmp_path / "t.db"), only=["nope"])
    from lib.prod_analytics.__main__ import main
    assert main(["sync", "--only", "nope"]) == 2


def test_the_same_generation_copied_to_another_folder_counts_once(tmp_path, monkeypatch):
    adapter.use(None)
    root = _series(tmp_path, monkeypatch)
    for d in ("a", "b"):
        (root / d).mkdir()
        (root / d / "x.png").write_bytes(b"x")
        (root / d / "x.png.json").write_text(json.dumps({"tool": "comfyui_qwen_image", "created_at": "2026-01-01T00:00:00Z",
                                                         "seed": 7, "prompt": "p", "model": "m"}))
    (root / "b" / "y.png.json").write_text(json.dumps({"tool": "comfyui_qwen_image", "created_at": "2026-01-01T00:00:00Z",
                                                       "seed": 8, "prompt": "p"}))
    con = db.connect(tmp_path / "t.db")
    assert pipeline.collect_sidecars(con) == 2
    assert pipeline.collect_sidecars(con) == 0
