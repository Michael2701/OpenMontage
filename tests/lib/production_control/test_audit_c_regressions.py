"""Regressions for the Phase 4 blind OpenMontage review (docs: FilmCrewCodex phase4/AUDIT_C_OM_REGRESSION.md)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from lib.production_control import guard
from tests.lib.production_control.fakes import CALLS, FakePaidVideo

OM = Path(__file__).resolve().parents[3]


def test_c1_long_free_text_with_slash_is_not_treated_as_a_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    CALLS.clear()
    prompt = "a " * 130 + "shot on 35mm, f/1.8"                    # > 255 bytes before the first '/'
    cyr = "Кадр " * 60 + "скорость 45 км/ч"
    for text in (prompt, cyr, "x" * 5000 + "/y", "line one\nline/two"):
        r = FakePaidVideo().execute({"shot_id": "x", "prompt": text, "output_path": str(tmp_path / "o.mp4")})
        assert r.success, r.error


def test_c1_in_controlled_mode_long_prompt_still_reaches_the_guard(proj):
    proj.standard()
    r = FakePaidVideo().execute(proj.video_inputs(prompt="b " * 140 + "w/ fog"))
    assert r.success, r.error


def test_m1_super_execute_in_a_subclass_is_one_operation(proj):
    class Wrapper(FakePaidVideo):
        def execute(self, inputs):
            return super().execute(inputs)

    proj.standard()
    r = Wrapper().execute(proj.video_inputs())
    assert r.success, r.error and len(CALLS) == 1


def test_m2_deleted_working_directory_does_not_crash_paid_calls(tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    r = FakePaidVideo().execute({"shot_id": "x", "output_path": str(tmp_path / "o.mp4")})
    assert r.success


def test_major_m1_emitted_analytics_records_are_accepted_by_sync(proj, tmp_path, monkeypatch):
    """The production-control record must pass the analytics schema (op_type/status/category CHECKs) and keep one
    natural key per operation."""
    from lib.prod_analytics import db
    from lib.prod_analytics.sources import pipeline

    series = tmp_path / "series"
    (series / "analytics").mkdir(parents=True)
    ops = series / "analytics/ops.jsonl"
    monkeypatch.setenv("OM_ANALYTICS_OPS", str(ops))
    proj.bindings["instrument"]["analytics"] = {"pattern": r"(sc\d+)/(sh\d+)", "unit": "u01", "clip": "{1}-{2}"}
    proj.write_json(".fcc/bindings.json", proj.bindings)
    proj.standard()
    FakePaidVideo.actual = 22
    assert FakePaidVideo().execute(proj.video_inputs()).success
    FakePaidVideo.mode = "fail"
    FakePaidVideo().execute(proj.video_inputs(attempt=2))
    monkeypatch.setattr(pipeline, "ANALYTICS", series / "analytics")
    con = db.connect(tmp_path / "a.db")
    assert pipeline.collect_ops(con) == 2
    rows = con.execute("SELECT op_type, status, clip FROM attempt ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("video", "COMPLETED", "sc01-sh01"), ("video", "FAILED", "sc01-sh01")]
    charges = con.execute("SELECT resource, amount FROM charge").fetchall()
    assert charges == [] or all(r[0] in ("kling_credits", "usd", "elevenlabs_chars") for r in charges)


def test_major_m1_status_and_op_type_values_are_schema_valid():
    d = guard.Decision(True, tool="t", unit="u", operation="generation.audio.sfx", authority="a", project_id="p")
    for state in ("completed", "failed", "released", "unknown", "reserved"):
        row = {"op_id": "op-1", "resource": "elevenlabs_chars", "consumed": 60.0, "actual": None, "state": state,
               "attempt": 1}
        rec = guard.analytics_record(d, row, {}, None)
        assert rec["op_type"] == "music_sfx"
        assert rec["status"] in ("QUEUED", "RUNNING", "COMPLETED", "ACCEPTED", "FAILED", "REJECTED", "CANCELLED",
                                 "SUPERSEDED")
        assert rec["category"] == "external_wait" and rec["key"] == "control-op-1"


def test_m4_runner_reports_unknown_tool_and_bad_json_as_json(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    for args in (["no_such_tool", "--inputs", str(bad)], ["kling_cli_video", "--inputs", str(bad)]):
        r = subprocess.run([sys.executable, "-m", "tools.run", *args], cwd=str(OM), capture_output=True, text=True,
                           timeout=300)
        assert r.returncode == 2
        assert json.loads(r.stdout.strip().splitlines()[-1])["success"] is False


def test_m5_sfx_wrong_suffix_is_refused_before_the_paid_request(tmp_path, monkeypatch):
    from tools.audio.elevenlabs_sfx import ElevenLabsSFX
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setattr("tools.audio.elevenlabs_sfx.requests.post",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
    r = ElevenLabsSFX().execute({"text": "door", "output_path": str(tmp_path / "x.wav")})
    assert not r.success and r.data["provider_submitted"] is False
