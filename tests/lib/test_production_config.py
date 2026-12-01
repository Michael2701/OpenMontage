"""Configuration of the fork's production tooling: machine settings (production_settings.yaml), the active series
(series.json → series_root), path attribution for the series layout, and the analytics rules that depend on them.
All data here is test data — no real series, budgets or dates."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib import production_settings
from lib.prod_analytics import attrib, budget, db, knowledge, seed, series_root
from lib.prod_analytics.sources import claude, pipeline


# ---------------------------------------------------------------- fixtures

@pytest.fixture()
def settings_yaml(tmp_path, monkeypatch):
    """Point production_settings at a temporary YAML file; returns a writer."""
    f = tmp_path / "production_settings.yaml"
    monkeypatch.setenv("OPENMONTAGE_PRODUCTION_SETTINGS", str(f))
    for env in ("COMFYUI_SERVER_URL", "RESOLVE_CONTAINER", "KLING_CLI", "OPENCV_ZOO"):
        monkeypatch.delenv(env, raising=False)
    production_settings.reload()

    def write(text: str) -> Path:
        f.write_text(text)
        production_settings.reload()
        return f
    yield write
    production_settings.reload()


def _series(projects: Path, sid: str, section: dict | None) -> Path:
    d = projects / "_series" / sid
    d.mkdir(parents=True)
    data = {"version": "1.0", "series_id": sid, "title": sid.upper(), "seasons": [], "units": []}
    if section is not None:
        data["production_analytics"] = section
    (d / "series.json").write_text(json.dumps(data))
    return d


# ---------------------------------------------------------------- production_settings

def test_settings_default_file_and_env_precedence(settings_yaml, monkeypatch):
    assert production_settings.get("resolve.container") == "davincibox"          # no file: built-in default
    settings_yaml("resolve:\n  container: testbox\nanalytics:\n  dashboard_port: '9001'\n")
    assert production_settings.get("resolve.container") == "testbox"             # file
    assert production_settings.get("analytics.dashboard_port") == 9001           # int coerced
    monkeypatch.setenv("RESOLVE_CONTAINER", "envbox")
    assert production_settings.get("resolve.container") == "envbox"              # env wins


def test_settings_paths_expand_home_and_errors(settings_yaml):
    settings_yaml("faces:\n  opencv_zoo: ~/zoo\n")
    assert production_settings.path("faces.opencv_zoo") == Path.home() / "zoo"
    with pytest.raises(KeyError):
        production_settings.get("no.such.key")
    settings_yaml("analytics: [unclosed\n")
    with pytest.raises(production_settings.SettingsError):
        production_settings.get("analytics.dashboard_port")
    settings_yaml("archives: just-a-string\n")
    with pytest.raises(production_settings.SettingsError):
        production_settings.get("archives")


# ---------------------------------------------------------------- series_root

def test_resolve_active_series(tmp_path):
    p = tmp_path / "projects"
    _series(p, "old", None)
    assert series_root.resolve(p, env={}) is None                               # nothing active
    d = _series(p, "show", {"active": True, "since": "2026-01-02T03:04:05Z", "extra_transcript_dirs": ["~/x"]})
    cfg = series_root.resolve(p, env={})
    assert cfg.series_dir == d and cfg.since == "2026-01-02T03:04:05Z"
    assert cfg.extra_transcript_dirs == (Path.home() / "x",) and cfg.analytics_dir == d / "analytics"


def test_resolve_rejects_two_active_and_non_utc_since(tmp_path):
    p = tmp_path / "projects"
    _series(p, "a", {"active": True})
    _series(p, "b", {"active": True})
    with pytest.raises(series_root.SeriesConfigError, match="more than one") as err:
        series_root.resolve(p, env={})
    assert str(p / "_series/a/series.json") in str(err.value) and str(p / "_series/b/series.json") in str(err.value)
    q = tmp_path / "q"
    _series(q, "c", {"active": True, "since": "2026-01-01T00:00:00+02:00"})
    with pytest.raises(series_root.SeriesConfigError, match="UTC"):
        series_root.resolve(q, env={})


def test_env_override_and_require(tmp_path, monkeypatch):
    d = _series(tmp_path / "projects", "show", {"active": False, "since": "2026-05-05T00:00:00Z"})
    cfg = series_root.resolve(tmp_path / "nowhere", env={"OM_ANALYTICS_SERIES_DIR": str(d)})
    assert cfg.series_dir == d and cfg.since == "2026-05-05T00:00:00Z"
    monkeypatch.setattr(series_root, "CONFIG", None)
    monkeypatch.setattr(series_root, "CONFIG_ERROR", None)    # independent of this machine's projects/ tree
    with pytest.raises(series_root.SeriesConfigError, match="no active series"):
        series_root.require()


# ---------------------------------------------------------------- attribution (series segment layout)

@pytest.mark.parametrize("path, unit, clip, op", [
    ("projects/_series/x/parts/u02_p03/frames/004.2_s7.png", "u02", "004.2", "frame_image"),
    ("projects/_series/x/parts/u02_p03/refs/K-A_18_s1.png", "u02", None, "reference_image"),
    ("projects/_series/x/units/u01/frames/sh003A_x.png", "u01", "003A", "frame_image"),   # legacy layout
    ("projects/_series/x/shared/library/approved/a.png", "library", None, "reference_image"),
])
def test_attribution_and_image_op_type(path, unit, clip, op):
    a = attrib.from_path(path)
    assert (a.unit, a.clip) == (unit, clip)
    assert attrib.image_op_type(path) == op


# ---------------------------------------------------------------- analytics rules

def _event(call_id: str, output: Path, event: str, ts: str) -> dict:
    e = {"ts": ts, "call_id": call_id, "tool": "comfyui_qwen_image", "event": event, "output_path": str(output)}
    return e | ({"success": True, "cost_usd": 0.0, "duration_s": 60} if event == "finish" else {})


def test_shared_events_file_counts_only_the_active_series(tmp_path, monkeypatch):
    series = tmp_path / "projects" / "_series"
    mine, other = series / "show" / "parts" / "u01_p01" / "frames", series / "old" / "frames"
    mine.mkdir(parents=True); other.mkdir(parents=True)
    monkeypatch.setattr(pipeline, "SERIES_ROOT", series / "show")
    lines = [_event("a", mine / "001.1_s1.png", "start", "2026-01-01T10:00:00+00:00"),
             _event("a", mine / "001.1_s1.png", "finish", "2026-01-01T10:01:00+00:00"),
             _event("b", other / "x.png", "start", "2026-01-01T10:00:00+00:00")]
    (series / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in lines))
    con = db.connect(tmp_path / "t.db")
    pipeline.collect_tool_events(con)
    rows = con.execute("SELECT op_type, clip, status FROM attempt").fetchall()
    assert [tuple(r) for r in rows] == [("frame_image", "001.1", "COMPLETED")]


def test_seed_reads_prices_and_subscriptions_from_the_settings(tmp_path, settings_yaml):
    settings_yaml("pricing:\n  - {provider: acme, model: m1, unit: request, price: 0.5, resource: usd,\n"
                  "     effective_from: '2026-01-01', conditions: null, source: test sheet}\n"
                  "subscriptions:\n  - {provider: acme, plan: Pro, monthly_usd: 10, started_on: '2026-01-01', source: test}\n")
    con = db.connect(tmp_path / "t.db")
    seed.seed(con)
    seed.seed(con)                                                 # idempotent
    assert con.execute("SELECT provider, price, resource FROM pricing").fetchall()[0][:] == ("acme", 0.5, "usd")
    assert con.execute("SELECT COUNT(*) FROM subscription").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM budget").fetchone()[0] == 0         # budgets are never seeded


def test_seed_with_no_settings_writes_nothing(tmp_path, settings_yaml):
    settings_yaml("comfyui:\n  url: http://x:1\n")
    con = db.connect(tmp_path / "t.db")
    seed.seed(con)
    assert con.execute("SELECT COUNT(*) FROM pricing").fetchone()[0] == 0


def test_a_pricing_row_without_its_source_is_a_settings_error(tmp_path, settings_yaml):
    settings_yaml("pricing:\n  - {provider: acme, unit: request, price: 1, resource: usd, effective_from: '2026-01-01'}\n")
    with pytest.raises(production_settings.SettingsError):
        seed.seed(db.connect(tmp_path / "t.db"))


# ---------------------------------------------------------------- owner decisions from the series' registries

def test_registries_default_and_configured(tmp_path):
    p = tmp_path / "projects"
    _series(p, "show", {"active": True})
    assert series_root.resolve(p, env={}).registries == series_root.DEFAULT_REGISTRIES
    q = tmp_path / "q"
    _series(q, "show", {"active": True, "registries": ["assets/registry.json"]})
    assert series_root.resolve(q, env={}).registries == ("assets/registry.json",)


def test_registry_decisions_reach_attempts(tmp_path, monkeypatch):
    series = tmp_path / "projects" / "_series" / "show"
    refs = series / "parts" / "u01_p01" / "refs"; refs.mkdir(parents=True)
    (series / "assets").mkdir()
    monkeypatch.setattr(pipeline, "SERIES_ROOT", series)
    monkeypatch.setattr(pipeline, "REGISTRIES", ["assets/registry.json"])
    con = db.connect(tmp_path / "t.db")
    for n in ("a", "b", "c"):
        db.upsert_attempt(con, f"tool:{n}", provider="comfyui", op_type="reference_image", status="COMPLETED",
                          source="tool_events", output_path=str(refs / f"{n}.png"))
    assets = {f"x-v0{i}": {"file_path": str(refs / f"{n}.png"), "status": st}
              for i, (n, st) in enumerate([("a", "APPROVED"), ("b", "REJECTED"), ("c", "REVIEW")])}
    (series / "assets" / "registry.json").write_text(json.dumps({"version": 1, "season": 1, "assets": assets}))
    (series / "shared" / "library").mkdir(parents=True)          # a legacy-layout file is not read when configured
    (series / "shared" / "library" / "registry.json").write_text(json.dumps({"assets": {
        "y": {"file_path": str(refs / "c.png"), "status": "REJECTED"}}}))
    assert pipeline.collect_registry(con) == 3
    got = dict(con.execute("SELECT natural_key, status FROM attempt").fetchall())
    assert got == {"tool:a": "ACCEPTED", "tool:b": "REJECTED", "tool:c": "COMPLETED"}


@pytest.mark.parametrize("folder, op", [("refs", "reference_image"), ("frames", "frame_image")])
def test_kling_still_type_follows_its_folder(tmp_path, monkeypatch, folder, op):
    series = tmp_path / "projects" / "_series" / "show"
    seg = series / "parts" / "u01_p01"; (seg / folder).mkdir(parents=True)
    monkeypatch.setattr(pipeline, "SERIES_ROOT", series)
    job = {"shot_id": "u01-p01-001.1", "command": "image_to_image", "model": "kling-image-o1",
           "generationId": "G1", "state": "downloaded", "last_status": "COMPLETED",
           "output_path": str(seg / folder / "x.png"), "creditsConsumed": "8"}
    (seg / "kling_jobs.json").write_text(json.dumps({"jobs": {"k": job}}))
    con = db.connect(tmp_path / "t.db")
    pipeline.collect_kling(con)
    assert con.execute("SELECT op_type FROM attempt").fetchone()[0] == op


def test_transcripts_before_since_are_not_counted(tmp_path):
    d = tmp_path / "tr"; d.mkdir()
    ent = [{"type": "user", "uuid": "u1", "timestamp": "2026-02-27T10:00:00Z", "message": {"content": "old"}},
           {"type": "user", "uuid": "u2", "timestamp": "2026-03-01T10:00:00Z", "message": {"content": "new"}},
           {"type": "assistant", "timestamp": "2026-03-01T10:01:00Z", "message": {"content": [{"type": "text", "text": "ok"}]}}]
    (d / "s.jsonl").write_text("".join(json.dumps(e) + "\n" for e in ent))
    con = db.connect(tmp_path / "t.db")
    claude.collect_transcripts(con, d, since="2026-02-28T00:00:00Z")
    acts = {r[0] for r in con.execute("SELECT category FROM activity")}
    assert "owner_wait" not in acts            # counted from 'old' there would be a 2-day owner wait (< 7-day cap)
    con2 = db.connect(tmp_path / "t2.db")
    claude.collect_transcripts(con2, d, since="2026-02-01T00:00:00Z")
    assert "owner_wait" in {r[0] for r in con2.execute("SELECT category FROM activity")}   # control: window includes it


def test_archived_series_evidence_points_at_the_archive(settings_yaml):
    settings_yaml("archives:\n  oldshow: ~/archives/oldshow.zip\n")
    ev = knowledge._file_evidence("projects/_series/oldshow/units/e1/a.png")
    assert ev == {"kind": "archived_file", "archive": str(Path.home() / "archives/oldshow.zip"),
                  "path": "oldshow/units/e1/a.png"}
    assert knowledge._file_evidence("lib/prod_analytics/qc.py") == {"kind": "file", "path": "lib/prod_analytics/qc.py"}


def test_moved_file_is_reattributed_from_its_sidecar(tmp_path, monkeypatch):
    """A frame generated in one folder and moved to the series layout gets the unit/clip of its current path."""
    series = tmp_path / "projects" / "_series" / "show"
    old, new = series / "parts" / "tmp" / "frames", series / "parts" / "u01_p01" / "frames"
    old.mkdir(parents=True); new.mkdir(parents=True)
    monkeypatch.setattr(pipeline, "SERIES_ROOT", series)
    ev = [_event("c", old / "002.3_s1.png", "start", "2026-01-01T10:00:00+00:00"),
          _event("c", old / "002.3_s1.png", "finish", "2026-01-01T10:01:00+00:00")]
    (series.parent / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in ev))
    (new / "002.3_s1.png").write_bytes(b"png")
    (new / "002.3_s1.png.json").write_text(json.dumps({"tool": "comfyui_qwen_image", "model": "m", "seed": 1,
                                                       "created_at": "2026-01-01T10:01:00Z", "cost_usd": 0.0}))
    con = db.connect(tmp_path / "t.db")
    pipeline.collect_tool_events(con)
    pipeline.collect_sidecars(con)
    row = con.execute("SELECT u.code, a.clip, a.output_path FROM attempt a JOIN unit u ON u.id=a.unit_id").fetchall()
    assert [tuple(r) for r in row] == [("u01", "002.3", str(new / "002.3_s1.png"))]


def test_error_event_without_output_is_recorded_for_a_series_call(tmp_path, monkeypatch):
    series = tmp_path / "projects" / "_series"
    frames = series / "show" / "parts" / "u01_p01" / "frames"; frames.mkdir(parents=True)
    monkeypatch.setattr(pipeline, "SERIES_ROOT", series / "show")
    ev = [_event("e", frames / "001.1_s1.png", "start", "2026-01-01T10:00:00+00:00"),
          {"ts": "2026-01-01T10:02:00+00:00", "call_id": "e", "tool": "comfyui_qwen_image", "event": "error",
           "error": "boom", "duration_s": 120},
          {"ts": "2026-01-01T10:03:00+00:00", "call_id": "other", "tool": "comfyui_qwen_image", "event": "error",
           "error": "not ours", "duration_s": 1}]
    (series / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in ev))
    con = db.connect(tmp_path / "t.db")
    pipeline.collect_tool_events(con)
    assert [tuple(r) for r in con.execute("SELECT natural_key, status FROM attempt")] == [("tool:e", "FAILED")]


def test_bad_series_config_fails_only_at_require(tmp_path, monkeypatch):
    p = tmp_path / "projects"
    d = p / "_series" / "broken"; d.mkdir(parents=True)
    (d / "series.json").write_text("{ not json")
    with pytest.raises(series_root.SeriesConfigError):
        series_root.resolve(p, env={})
    monkeypatch.setattr(series_root, "CONFIG", None)
    monkeypatch.setattr(series_root, "CONFIG_ERROR", series_root.SeriesConfigError("broken series.json"))
    with pytest.raises(series_root.SeriesConfigError, match="broken"):
        series_root.require()


def test_comfyui_url_precedence(settings_yaml, monkeypatch):
    from lib.comfyui_client import ConfiguredComfyUIClient
    monkeypatch.delenv("COMFYUI_IMAGE_SERVER_URL", raising=False)
    c = ConfiguredComfyUIClient(capability="image")
    assert c.server_url == "http://127.0.0.1:8188" and c.is_default_url             # nothing configured
    settings_yaml("comfyui:\n  url: http://gpu-box:8188/\n")
    c = ConfiguredComfyUIClient(capability="image")
    assert c.server_url == "http://gpu-box:8188" and not c.is_default_url           # YAML
    monkeypatch.setenv("COMFYUI_IMAGE_SERVER_URL", "http://cap:1")
    assert ConfiguredComfyUIClient(capability="image").server_url == "http://cap:1"  # capability env wins


@pytest.mark.parametrize("bad", ["assets/registry.json", [], ["/abs/registry.json"], ["~/r.json"], [""]])
def test_registries_must_be_relative_glob_list(tmp_path, bad):
    _series(tmp_path / "projects", "show", {"active": True, "registries": bad})
    with pytest.raises(series_root.SeriesConfigError, match="registries"):
        series_root.resolve(tmp_path / "projects", env={})


def test_registry_decision_reaches_an_attempt_recorded_later(tmp_path, monkeypatch):
    series = tmp_path / "projects" / "_series" / "show"
    refs = series / "parts" / "u01_p01" / "refs"; refs.mkdir(parents=True)
    (series / "assets").mkdir()
    monkeypatch.setattr(pipeline, "SERIES_ROOT", series)
    monkeypatch.setattr(pipeline, "REGISTRIES", ["assets/registry.json"])
    (series / "assets" / "registry.json").write_text(json.dumps({"assets": {
        "x-v01": {"file_path": str(refs / "a.png"), "status": "APPROVED"}}}))
    con = db.connect(tmp_path / "t.db")
    pipeline.collect_registry(con)                                  # registry seen before the attempt exists
    db.upsert_attempt(con, "kling:late", provider="kling", op_type="reference_image", status="COMPLETED",
                      source="kling", output_path=str(refs / "a.png"))
    pipeline.collect_registry(con)                                  # unchanged registry: still applied
    assert con.execute("SELECT status FROM attempt").fetchone()[0] == "ACCEPTED"


def test_kling_still_not_downloaded_yet_counts_as_a_frame(tmp_path, monkeypatch):
    series = tmp_path / "projects" / "_series" / "show"
    seg = series / "parts" / "u01_p01"; seg.mkdir(parents=True)
    monkeypatch.setattr(pipeline, "SERIES_ROOT", series)
    job = {"shot_id": "u01-p01-001.1", "command": "image_to_image", "model": "kling-image-o1",
           "generationId": "G2", "state": "submitted", "last_status": "PROCESSING", "creditsConsumed": "8"}
    (seg / "kling_jobs.json").write_text(json.dumps({"jobs": {"k": job}}))
    con = db.connect(tmp_path / "t.db")
    pipeline.collect_kling(con)
    assert con.execute("SELECT op_type FROM attempt").fetchone()[0] == "frame_image"
