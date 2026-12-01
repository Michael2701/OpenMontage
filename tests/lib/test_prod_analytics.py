"""Production analytics: synthetic fixtures only (no paid calls, no real project data)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from lib.prod_analytics import budget, db, report
from lib.prod_analytics.attrib import from_kling_shot_id, from_path
from lib.prod_analytics.sources import claude, pipeline




@pytest.fixture()
def env(tmp_path, monkeypatch):
    series = tmp_path / "projects" / "_series" / "show"
    ep = series / "units" / "u01"
    (ep / "shots").mkdir(parents=True)
    (ep / "lipsync").mkdir()
    (series / "analytics").mkdir(parents=True)
    (series / "docs" / "production" / "manifests").mkdir(parents=True)
    monkeypatch.setattr(pipeline, "SERIES_ROOT", series)
    monkeypatch.setattr(pipeline, "ANALYTICS", series / "analytics")
    monkeypatch.setattr(pipeline, "PROJECTS_DIR", tmp_path / "projects")
    con = db.connect(tmp_path / "t.db")
    return con, series, ep


def _kling_ledger(ep: Path, jobs: dict) -> None:
    (ep / "kling_jobs.json").write_text(json.dumps({"jobs": jobs}))


JOB = {"shot_id": "u01-003A", "attempt": "1", "command": "image_to_video", "model": "kling-video-v2_5",
       "arguments": {"duration": "10", "resolution": "720p"}, "generationId": "GENAAAA1111",
       "creditsConsumed": "30", "state": "downloaded", "last_status": "COMPLETED",
       "submitted_at": "2026-11-13T10:00:00+00:00", "finished_at": "2026-11-13T10:02:30+00:00"}


def test_attribution():
    a = from_path("/x/projects/_series/show/units/u01/frames/sh003A_start_c1.png")
    assert (a.unit, a.shot, a.clip) == ("u01", "003", "003A")
    a = from_path("/x/show/units/u01/lipsync/sh012_A_fal_composite_a1.mov")
    assert (a.shot, a.clip) == ("012", "012A")
    assert from_path("/x/show/parts/extras/u03/shots/a.mp4").unit == "extra-u03"
    assert from_path("/x/show/shared/library/references/x.png").unit == "library"
    assert from_kling_shot_id("u01-002B").clip == "002B"


def test_kling_idempotent_and_no_double_charge(env):
    con, series, ep = env
    _kling_ledger(ep, {"k1": JOB})
    assert pipeline.collect_kling(con) == 1
    assert pipeline.collect_kling(con) == 0              # unchanged file -> skipped
    # the same job polled again / file rewritten with an extra field -> still one attempt, one charge
    _kling_ledger(ep, {"k1": dict(JOB, polled_at="2026-11-13T10:03:00+00:00")})
    pipeline.collect_kling(con)
    assert con.execute("SELECT COUNT(*) FROM attempt").fetchone()[0] == 1
    assert con.execute("SELECT SUM(amount) FROM charge WHERE resource='kling_credits'").fetchone()[0] == 30
    row = con.execute("SELECT duration_s, status FROM attempt").fetchone()
    assert row[0] == 150 and row[1] == "COMPLETED"


def test_kling_price_table_charge_replaces_the_pre_submit_estimate(env):
    """T19: a frame job without creditsConsumed but settled at the verified price is booked at that price (basis
    estimated, the note names the price table), not at the 32 upper-bound estimate."""
    con, series, ep = env
    job = dict(JOB, creditsConsumed=None, estimate=32, estimate_basis="upper_bound_unverified")
    _kling_ledger(ep, {"k1": job})
    pipeline.collect_kling(con)
    assert tuple(con.execute("SELECT amount, basis FROM charge").fetchone()) == (32, "estimated")
    _kling_ledger(ep, {"k1": dict(job, credits_charged=8.0, credits_basis="price-table",
                                  credits_price="kling-image-v3_0_omni 2/image")})
    pipeline.collect_kling(con)
    amount, basis, note = con.execute("SELECT amount, basis, note FROM charge").fetchone()
    assert (amount, basis) == (8, "estimated") and "price table" in note


def test_status_never_moves_back_and_basis_never_downgrades(env):
    con = env[0]
    with db.tx(con):
        aid = db.upsert_attempt(con, "x", provider="kling", op_type="video", status="ACCEPTED", source="t")
        db.upsert_attempt(con, "x", provider="kling", op_type="video", status="COMPLETED", source="t")
        db.set_charge(con, aid, "kling_credits", 50, "actual")
        db.set_charge(con, aid, "kling_credits", 45, "estimated")
    assert con.execute("SELECT status FROM attempt").fetchone()[0] == "ACCEPTED"
    assert tuple(con.execute("SELECT amount, basis FROM charge").fetchone()) == (50, "actual")


def test_tool_events_offset_and_partial_line(env):
    con, series, ep = env
    log = series.parent / "events.jsonl"
    start = {"ts": "2026-11-13T10:00:00+00:00", "call_id": "c1", "tool": "comfyui_qwen_image", "event": "start",
             "output_path": str(ep / "frames" / "sh003A_x.png")}
    log.write_text(json.dumps(start) + "\n" + '{"ts": "2026-11-13T10:05')       # torn last line
    pipeline.collect_tool_events(con)
    assert con.execute("SELECT status FROM attempt").fetchone()[0] == "RUNNING"
    fin = dict(start, ts="2026-11-13T10:05:00+00:00", event="finish", success=True, cost_usd=0.0, duration_s=300)
    log.write_text(json.dumps(start) + "\n" + json.dumps(fin) + "\n")
    pipeline.collect_tool_events(con)
    pipeline.collect_tool_events(con)
    r = con.execute("SELECT status, duration_s, clip FROM attempt").fetchone()
    assert tuple(r) == ("COMPLETED", 300, "003A")
    assert con.execute("SELECT COUNT(*) FROM activity").fetchone()[0] == 1


def test_image_job_is_a_frame_image_with_all_files(env):
    con, series, ep = env
    f1, f2 = ep / "a_1.png", ep / "a_2.png"
    f1.write_bytes(b"x"); f2.write_bytes(b"x")
    _kling_ledger(ep, {"k3": dict(JOB, generationId="gen-img", command="image_to_image", file=str(f1),
                                  files=[str(f1), str(f2)], inputs={"image_1": str(ep / "ref.png")})})
    pipeline.collect_kling(con)
    att = con.execute("SELECT id, op_type FROM attempt WHERE external_id='gen-img'").fetchone()
    assert att[1] == "frame_image"
    assert con.execute("SELECT COUNT(*) FROM asset WHERE produced_by=? AND kind='image'", (att[0],)).fetchone()[0] == 2
    assert con.execute("SELECT role FROM attempt_input WHERE attempt_id=?", (att[0],)).fetchone()[0] == "reference"


def test_union_seconds():
    iv = [("2026-01-01T00:00:00Z", "2026-01-01T00:10:00Z"), ("2026-01-01T00:05:00Z", "2026-01-01T00:20:00Z"),
          ("2026-01-01T01:00:00Z", "2026-01-01T01:01:00Z")]
    assert report.union_seconds(iv) == 1260


def test_transcript_tools_turns_and_owner_wait(env, tmp_path):
    con = env[0]
    d = tmp_path / "tr"
    d.mkdir()
    ent = [
        {"type": "user", "uuid": "u1", "timestamp": "2026-11-13T10:00:00Z", "message": {"content": "do it"}},
        {"type": "assistant", "timestamp": "2026-11-13T10:00:05Z", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "ls projects/_series/show/units/u01/shots"}}]}},
        {"type": "user", "timestamp": "2026-11-13T10:00:35Z", "toolUseResult": {},
         "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}},
        {"type": "assistant", "timestamp": "2026-11-13T10:01:00Z", "message": {"content": [{"type": "text", "text": "done"}]}},
        {"type": "user", "uuid": "u2", "timestamp": "2026-11-13T11:01:00Z", "message": {"content": "next"}},
    ]
    (d / "s.jsonl").write_text("".join(json.dumps(e) + "\n" for e in ent))
    claude.collect_transcripts(con, d, since="2026-01-01T00:00:00Z")
    claude.collect_transcripts(con, d, since="2026-01-01T00:00:00Z")   # idempotent
    rows = {r[0]: r[1] for r in con.execute("SELECT category, duration_s FROM activity")}
    assert rows == {"claude_tool": 30, "claude_turn": 60, "owner_wait": 3600}
    unit = con.execute("SELECT u.code FROM activity a JOIN unit u ON u.id=a.unit_id WHERE category='claude_tool'").fetchone()
    assert unit[0] == "u01"


def test_experiment_flow_requires_owner_words(env, tmp_path):
    from lib.prod_analytics import optimize
    con = env[0]
    code = optimize.propose(con, title="t", problem="p", stage="video", hypothesis="h", change="c",
                            baseline_units=["u01"], test_scope="u02")
    assert code == "EXP-001"
    with pytest.raises(ValueError, match="owner"):
        optimize.set_experiment_status(con, code, "APPROVED")
    with pytest.raises(ValueError, match="not allowed"):
        optimize.set_experiment_status(con, code, "ACCEPTED", owner_statement="x")
    optimize.set_experiment_status(con, code, "APPROVED", owner_statement="approved, try it")
    optimize.set_experiment_status(con, code, "TESTING")
    with pytest.raises(ValueError, match="outcome"):
        optimize.set_experiment_status(con, code, "REJECTED")
    optimize.set_experiment_status(con, code, "REJECTED", outcome="insufficient_evidence")
    ev = [r[0] for r in con.execute("SELECT status FROM experiment_event ORDER BY id")]
    assert ev == ["PROPOSED", "APPROVED", "TESTING", "REJECTED"]


def test_report_and_knowledge_from_records_only(env, tmp_path):
    from lib.prod_analytics import knowledge, optimize
    con, series, ep = env
    _kling_ledger(ep, {"k1": JOB})
    pipeline.collect_kling(con)
    rec = lambda **kw: json.dumps(dict({"type": "knowledge", "category": "failure_pattern", "stage": "video",  # noqa: E731
                                        "title": "t", "body": "b", "confidence": "observed_once"}, **kw)) + "\n"
    (series / "analytics" / "knowledge.jsonl").write_text(
        rec(code="K-1", evidence=[["kling", "GENAAAA"]]) + rec(code="K-2", evidence=[["kling", "NOSUCHGEN"]])
        + rec(code="K-3", status="retracted", status_note="RETRACTED: test")
        + json.dumps({"type": "config", "component": "c", "version": "v1", "content": {"a": 1}}) + "\n")
    knowledge.seed(con)
    knowledge.seed(con)                                 # idempotent
    assert con.execute("SELECT COUNT(*) FROM knowledge").fetchone()[0] == 3
    assert con.execute("SELECT COUNT(*) FROM config_version").fetchone()[0] == 1
    assert "attempt" in con.execute("SELECT evidence_json FROM knowledge WHERE code='K-1'").fetchone()[0]
    assert con.execute("SELECT status, body FROM knowledge WHERE code='K-3'").fetchone()[:] == ("retracted", "b\n\nRETRACTED: test")
    # evidence that is not in this DB stays explicitly unresolved, never invented
    ev = con.execute("SELECT evidence_json FROM knowledge WHERE code='K-2'").fetchone()[0]
    assert "unresolved" in ev
    p = optimize.write_report(con, ["u01"], tmp_path / "rep")
    txt = p.read_text()
    assert "| u01 | 30 |" in txt and "Not written" in txt
    assert con.execute("SELECT COUNT(*) FROM analysis_report").fetchone()[0] == 1


def test_reaper_closes_abandoned_tool_calls(env):
    from datetime import datetime, timezone
    from lib.prod_analytics.sources import reaper
    con, series, ep = env
    db.upsert_attempt(con, "tool:a1", provider="comfyui", op_type="frame_image", status="RUNNING", source="tool_events",
                      started_at="2026-11-13T10:00:00Z", provenance="events.jsonl call a1 (comfyui_qwen_image)")
    db.upsert_attempt(con, "tool:a2", provider="comfyui", op_type="frame_image", status="RUNNING", source="tool_events",
                      started_at="2026-11-13T10:59:30Z", provenance="events.jsonl call a2 (comfyui_qwen_image)")
    db.upsert_attempt(con, "tool:a3", provider="local", op_type="other", status="RUNNING", source="tool_events",
                      started_at="2026-11-13T10:00:00Z", provenance="events.jsonl call a3 (some_tool)")
    now = datetime(2026, 11, 13, 11, 0, tzinfo=timezone.utc)
    assert reaper.reap(con, now=now, comfy_idle=lambda: False) == 0        # ComfyUI busy: nothing is closed
    assert reaper.reap(con, now=now, comfy_idle=lambda: True) == 1         # idle: a1 closed, a2 still in grace
    st = dict(con.execute("SELECT natural_key, status FROM attempt").fetchall())
    assert st == {"tool:a1": "CANCELLED", "tool:a2": "RUNNING", "tool:a3": "RUNNING"}
    later = datetime(2026, 11, 13, 17, 0, tzinfo=timezone.utc)              # beyond the 6 h default runtime
    assert reaper.reap(con, now=later, comfy_idle=lambda: None) == 2
    assert all(s == "CANCELLED" for (s,) in con.execute("SELECT status FROM attempt"))
    reason = con.execute("SELECT rejection_reason FROM attempt WHERE natural_key='tool:a1'").fetchone()[0]
    assert reason.startswith("aborted:")


# ---- review findings ---------------------------------------------------------------------------------

def test_bad_record_is_quarantined_not_blocking(env):
    con, series, ep = env
    log = series / "analytics" / "ops.jsonl"
    good = {"key": "k2", "op_type": "composite", "unit": "u01", "status": "COMPLETED",
            "charges": [{"resource": "usd", "amount": 1.0, "basis": "actual"}]}
    bad = {"key": "k1", "op_type": "qc_flicker", "unit": "u01"}            # violates the op_type CHECK
    log.write_text(json.dumps(bad) + "\n" + json.dumps(good) + "\n")
    pipeline.collect_ops(con)
    assert con.execute("SELECT COUNT(*) FROM attempt WHERE natural_key='op:k2'").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM attempt WHERE natural_key='op:k1'").fetchone()[0] == 0
    notes = [json.loads(l) for l in (series / "analytics" / "notifications.jsonl").read_text().splitlines()]
    assert any(n["kind"] == "rejected_record" and n["source"] == "ops" for n in notes)
    pipeline.collect_ops(con)                                                 # offset advanced: not re-read
    assert con.execute("SELECT COUNT(*) FROM attempt WHERE natural_key LIKE 'op:%'").fetchone()[0] == 1


def test_nested_kling_ledger_is_read(env):
    con, series, ep = env
    nested = ep / "scenes" / "sc01"
    nested.mkdir(parents=True)
    (nested / "kling_jobs.json").write_text(json.dumps({"jobs": {"k": dict(JOB, generationId="GENNESTED1")}}))
    pipeline.collect_kling(con)
    assert con.execute("SELECT COUNT(*) FROM attempt WHERE external_id='GENNESTED1'").fetchone()[0] == 1


def test_unit_prefix_attribution_matches_budget_check():
    from lib.prod_analytics.attrib import from_kling_shot_id
    assert from_kling_shot_id("u01-E1-master").unit == "u01"
    assert from_kling_shot_id("extra-u01-001").unit == "extra-u01"
    assert from_kling_shot_id("extra-u03-001").unit == "extra-u03"
    assert from_kling_shot_id("u01-cal-E1").clip == "CAL-E1"


def test_moved_image_sidecar_merges_into_tool_attempt(env):
    con, series, ep = env
    old = ep / "frames" / "a.png"
    new = ep / "frames" / "rejected" / "a.png"
    new.parent.mkdir(parents=True)
    new.write_bytes(b"x")
    db.upsert_attempt(con, "tool:c1", provider="comfyui", op_type="frame_image", status="COMPLETED",
                      source="tool_events", output_path=str(old), finished_at="2026-11-13T10:00:05Z")
    (Path(str(new) + ".json")).write_text(json.dumps({"tool": "comfyui_qwen_image", "created_at": "2026-11-13T10:00:00+00:00",
                                                     "seed": 1, "model": "qwen-image-edit-2511"}))
    pipeline.collect_sidecars(con)
    rows = con.execute("SELECT natural_key, output_path FROM attempt").fetchall()
    assert len(rows) == 1 and rows[0][0] == "tool:c1" and rows[0][1] == str(new)


def test_dedupe_merges_existing_duplicate_and_keeps_stronger_status(env):
    con, series, ep = env
    db.upsert_attempt(con, "tool:c2", provider="comfyui", op_type="frame_image", status="COMPLETED",
                      source="tool_events", output_path="/x/references/b.png", finished_at="2026-11-13T10:00:05Z")
    db.upsert_attempt(con, "sidecar:/x/approved/b.png:2026", provider="comfyui", op_type="frame_image", status="ACCEPTED",
                      source="sidecar", output_path="/x/approved/b.png", finished_at="2026-11-13T10:00:00Z")
    assert pipeline.dedupe_sidecars(con) == 1
    r = con.execute("SELECT natural_key, status, output_path FROM attempt").fetchall()
    assert [tuple(x) for x in r] == [("tool:c2", "ACCEPTED", "/x/approved/b.png")]


def test_late_finish_overrides_reaper(env):
    con, series, ep = env
    out = str(ep / "frames" / "c.png")
    pipeline._tool_event(con, {"call_id": "z1", "tool": "comfyui_qwen_image", "event": "start",
                               "ts": "2026-11-13T10:00:00+00:00", "output_path": out})
    con.execute("UPDATE attempt SET status='CANCELLED', rejection_reason='aborted: test' WHERE natural_key='tool:z1'")
    pipeline._tool_event(con, {"call_id": "z1", "tool": "comfyui_qwen_image", "event": "finish", "success": True,
                               "ts": "2026-11-13T10:01:00+00:00", "duration_s": 60, "output_path": out})
    assert con.execute("SELECT status FROM attempt WHERE natural_key='tool:z1'").fetchone()[0] == "COMPLETED"


def test_failed_kling_state_is_failed(env):
    con, series, ep = env
    _kling_ledger(ep, {"k": dict(JOB, generationId="GENFAIL01", state="failed", last_status="error", creditsConsumed="15")})
    pipeline.collect_kling(con)
    assert con.execute("SELECT status FROM attempt WHERE external_id='GENFAIL01'").fetchone()[0] == "FAILED"


def test_compare_counts_clips_not_attempts(env):
    con, series, ep = env
    jobs = {f"k{i}": dict(JOB, generationId=f"GENCMP{i}", attempt=str(i)) for i in range(1, 4)}
    _kling_ledger(ep, jobs)
    pipeline.collect_kling(con)
    con.execute("UPDATE attempt SET status='SUPERSEDED' WHERE external_id='GENCMP1'")
    con.execute("UPDATE attempt SET status='ACCEPTED' WHERE external_id='GENCMP3'")
    from lib.prod_analytics import report
    rows = [r for r in report.compare(con) if r["model"] == "kling-video-v2_5"]
    assert rows and rows[0]["accepted"] == 1 and rows[0]["attempts_per_accepted"] == 3


def test_retry_failure_lands_on_the_previous_attempt_and_regeneration_report(env):
    """A retry's failure code, observation and hypothesis go to the attempt it judges; each
    attempt keeps its mode, prompt hash/version and the variables it changed; the report groups them."""
    con, series, ep = env
    fp1 = {"prompt": "p1", "start_frame": "f1", "references": "r", "model": "image_to_video:kling-video-v2_5", "arguments": "{}"}
    j1 = dict(JOB, generationId="GENRT1", attempt="1", prompt="Anna lifts the pot", fingerprint=fp1, prompt_version="v1")
    j2 = dict(JOB, generationId="GENRT2", attempt="2", prompt="Anna lifts the pot once", prompt_version="v2",
              fingerprint={**fp1, "prompt": "p2"}, changes={"changed": ["prompt"], "one_variable": True},
              retry={"failure_code": "prompt", "observed": "she lifts it twice", "hypothesis": "two verbs", "changed": ["prompt"]})
    _kling_ledger(ep, {"k2": j2, "k1": j1})                      # the retry comes first in the file: order does not matter
    pipeline.collect_kling(con)
    r1 = tuple(con.execute("SELECT failure_code, failure_observed, failure_hypothesis, prompt_version, mode FROM attempt "
                           "WHERE external_id='GENRT1'").fetchone())
    assert r1 == ("prompt", "she lifts it twice", "two verbs", "v1", "image_to_video")
    r2 = tuple(con.execute("SELECT changes_json, prompt_sha, failure_code FROM attempt WHERE external_id='GENRT2'").fetchone())
    assert json.loads(r2[0])["changed"] == ["prompt"] and r2[1] == "p2" and r2[2] is None
    con.execute("UPDATE attempt SET status='REJECTED' WHERE external_id='GENRT1'")
    con.execute("UPDATE attempt SET status='ACCEPTED' WHERE external_id='GENRT2'")
    reg = report.regeneration(con, "u01")
    assert reg["failures"] == [{"code": "prompt", "attempts": 1, "credits": 30.0}]
    assert reg["corrections"] == {"prompt": {"retries": 1, "accepted": 1, "acceptance": 1.0}}
    assert {r["value"]: r["accepted"] for r in reg["by_prompt_version"]} == {"v1": 0, "v2": 1}
    assert reg["credits_by_basis"] == {"actual": 60.0}


def test_decision_keeps_observation_and_hypothesis_apart(env):
    con, series, ep = env
    _kling_ledger(ep, {"k1": dict(JOB, generationId="GENDEC1")})
    pipeline.collect_kling(con)
    (series / "analytics" / "decisions.jsonl").write_text(json.dumps(
        {"decision": "REJECTED", "natural_key": "kling:GENDEC1", "reason": "the saucepan doubles at 2.4 s",
         "failure_code": "stochastic", "hypothesis": "model noise", "at": "2026-11-24T10:00:00Z"}) + "\n")
    pipeline.collect_decisions(con)
    a = tuple(con.execute("SELECT status, failure_code, failure_observed, failure_hypothesis FROM attempt").fetchone())
    assert a == ("REJECTED", "stochastic", "the saucepan doubles at 2.4 s", "model noise")
    d = tuple(con.execute("SELECT failure_code, hypothesis FROM decision").fetchone())
    assert d == ("stochastic", "model noise")


def test_sync_project_entry_point_syncs_that_series_folder(tmp_path):
    """E §2.4 fix 1: a production run outside OpenMontage (no Claude hook) ends with
    `python -m lib.prod_analytics sync --quiet --project <series folder>`; it syncs that folder only."""
    from lib.prod_analytics.__main__ import main
    show = tmp_path / "show"
    (show / "parts/u01_p01").mkdir(parents=True)
    (show / "series.json").write_text(json.dumps({"series_id": "show", "production_analytics": {
        "active": False, "registries": ["assets/registry.json"]}}))
    (show / "parts/u01_p01/kling_jobs.json").write_text(json.dumps({"jobs": {"k1": JOB}}))
    assert main(["sync", "--quiet", "--only", "kling", "--project", str(show)]) == 0
    con = db.connect(show / "analytics/production.db")
    assert con.execute("SELECT COUNT(*) FROM attempt WHERE external_id='GENAAAA1111'").fetchone()[0] == 1
    assert main(["sync", "--quiet", "--project", str(tmp_path / "missing")]) == 2
