"""FilmCrewCodex professional analytics: ingestion, correlation, metrics, API (synthetic fixtures only)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from lib.prod_analytics import api, db, report_fcc as R, retro_fcc
from lib.prod_analytics.sources import claude, fcc

LIB1, LIB2 = "a" * 64, "b" * 64


def manifest(lib: str, previs_sha: str = "p1") -> dict:
    return {"schema": "fcc.skills_manifest@1", "fcc_version": "0.2.0", "library_sha256": lib, "agents": {},
            "skills": {"fcc-wf-previs": {"kind": "workflow", "version": "0.1.0", "sha256": previs_sha,
                                         "requires": ["fcc-previs-spatial", "fcc-cinematography", "fcc-directing"],
                                         "requires_mode": "all"},
                       "fcc-wf-produce-scene": {"kind": "workflow", "version": "0.1.0", "sha256": "ps",
                                                "requires": ["fcc-wf-previs", "fcc-wf-review"], "requires_mode": "per-stage"},
                       "fcc-previs-spatial": {"kind": "skill", "version": "0.1.0", "sha256": "s1", "requires": []},
                       "fcc-cinematography": {"kind": "skill", "version": "0.1.0", "sha256": "s2", "requires": []},
                       "fcc-directing": {"kind": "skill", "version": "0.1.0", "sha256": "s3", "requires": []},
                       "fcc-editing": {"kind": "skill", "version": "0.1.0", "sha256": "s4", "requires": []}}}


def ev(eid: str, etype: str, ts: str, session: str = "S1", **kw) -> dict:
    return {"schema": "fcc.event@1", "event_id": eid, "type": etype, "ts": ts, "session_id": session,
            "project_id": "film", "fcc_version": "0.2.0", "library_sha256": LIB1, "source": "fcc-hook", **kw}


REVIEW_1 = """PACKET: 001.2-plan-1
## Dimension: framing — FAIL
F1 | Prop outside the frustum | prop top y_ndc -1.87 | CK-11.D2 | origin=camera spec | fix=re-solve camera
F3 | Probe reports PASS against its own data | crop_ok false | CI-5 | origin=probe | fix=fix verdict
## Dimension: continuity — FAIL
F3 | D-L has two panels instead of three | 2 raised panels, spec 3 | CI-9 | origin=set | fix=rebuild leaf
F4 | Thin headroom | 14 px | purpose: margin
F4 | Entering from behind the lens is intended | declared walk-in, information
F5 | prefer 85 mm | taste
VERDICT: FAIL
"""
REVIEW_2 = """PACKET: 001.2-plan-2
## Dimension: framing — FAIL
F1 | Prop outside the frustum | still out | CK-11.D2 | origin=camera spec | fix=re-solve
VERDICT: FAIL
"""


def write_project(root: Path, state_corr_status: str = "open", events: list[dict] | None = None,
                  lib: str = LIB1) -> Path:
    (root / ".fcc/runtime").mkdir(parents=True, exist_ok=True)
    (root / ".fcc/project.json").write_text(json.dumps({"project_id": "film", "authority": {"director": "filmcrewcodex"},
                                                        "roles": {"state": "parts/*/state/production.yaml"}}))
    (root / ".fcc/install.json").write_text(json.dumps({"installed_at": "2026-11-25T00:00:00Z", "runtime_version": "0.2.0"}))
    (root / ".fcc/runtime/skills_manifest.json").write_text(json.dumps(manifest(lib)))
    tel = root / ".fcc/telemetry"
    tel.mkdir(parents=True, exist_ok=True)
    if events is not None:
        (tel / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    rv = root / "reviews"
    rv.mkdir(exist_ok=True)
    ledger = []
    for pid, text, at in (("001.2-plan-1", REVIEW_1, "2026-11-25T10:00:00Z"), ("001.2-plan-2", REVIEW_2, "2026-11-25T12:00:00Z")):
        (rv / f"{pid}.md").write_text(text)
        sha = hashlib.sha256(text.encode()).hexdigest()
        (rv / f"{pid}.json").write_text(json.dumps({"schema": "fcc.review_record@1", "packet": pid, "unit": "u01_p02/001.2",
                                                    "verdict": "FAIL", "blocking": 3, "captured_at": at,
                                                    "record": f"reviews/{pid}.md", "record_sha256": sha}))
        ledger.append({"record_sha256": sha})
    (root / ".fcc/ledger").mkdir(exist_ok=True)
    (root / ".fcc/ledger/reviews.jsonl").write_text("".join(json.dumps(x) + "\n" for x in ledger))
    st = root / "parts/u01_p02/state"
    st.mkdir(parents=True, exist_ok=True)
    import yaml
    st_data = {
        "decisions_applied": [
            {"id": "D-CAM", "date": "2026-11-26", "unit": "u01_p02/001.2", "decision": "camera re-solved",
             "why": "reviews 001.2-plan-1 framing F1", "alternatives": ["keep"], "evidence": "probe",
             "rationale": "prop must read", "supersedes": "C-D", "skills": "fcc-cinematography, fcc-previs-spatial"},
            {"date": "2026-11-26", "unit": "u01_p02/001.2", "decision": "Ben walks at 0.8 m/s"}],
        "open_corrections": [
            {"id": "S1", "unit": "u01_p02/001.2", "origin": "environment-geometry", "artifact": "set",
             "finding": "review 001.2-plan-1 continuity F3: 2 raised panels, spec 3", "correction": "rebuild",
             "status": "closed", "note": "no defect: three panels exist"},
            {"id": "T2", "unit": "u01_p02/001.2", "origin": "technical-execution", "artifact": "probe",
             "finding": "review 001.2-plan-1 framing F3: probe PASS against its own data", "correction": "fix verdict",
             "status": state_corr_status, "tried": [{"change": "a"}, {"change": "b"}, {"change": "c"}]},
            {"id": "T9", "unit": "u01_p02/001.2", "origin": "technical-execution", "artifact": "probe",
             "finding": "tool crash found by the author", "correction": "fix", "status": "failed"},
            {"id": "X1", "unit": "u01_p02/001.2", "origin": "missing-reference", "artifact": "refs",
             "finding": "no approved prop reference", "correction": "ask the owner", "status": "open"}],
        "open_questions": [
            {"id": "Q1", "to": "director", "question": "which lens for 001.2?", "status": "open"},
            {"id": "Q9", "to": "owner", "reserved_basis": "budget", "question": "raise the budget?", "status": "open"}],
        "owner_interventions": [{"at": "2026-11-27T08:00:00Z", "what": "owner set the validation scope"}]}
    (st / "production.yaml").write_text(yaml.safe_dump(st_data))
    (root / "state").mkdir(exist_ok=True)
    (root / "state/gates.jsonl").write_text(
        json.dumps({"at": "2026-11-27T09:00:00Z", "allowed": False, "gate": "G-AUTH", "capability": "generation.video.submit",
                    "unit": "u01_p02/001.2", "reasons": ["no delegation"], "session": "S1"}) + "\n" +
        json.dumps({"at": "2026-11-27T10:00:00Z", "allowed": True, "gate": "ALL", "capability": "generation.video.submit",
                    "unit": "u01_p02/001.2", "reasons": [], "session": "S1"}) + "\n")
    own = root / ".fcc/owner/delegations"
    own.mkdir(parents=True, exist_ok=True)
    (own / "DLG-1.json").write_text(json.dumps({"type": "delegation", "id": "DLG-1", "issued_at": "2026-11-27T08:30:00Z",
                                                "statement": "001.2 within 250 credits"}))
    (own / "DLG-1.json.sig").write_text("sig")
    (own / "DLG-2.json").write_text(json.dumps({"type": "delegation", "id": "DLG-2", "issued_at": "2026-11-27T08:31:00Z"}))
    return root


EVENTS = [
    ev("e1", "session.started", "2026-11-27T08:00:00Z", start_source="startup"),
    ev("e2", "skill.invoked", "2026-11-27T08:01:00Z", skill="fcc-directing", skill_kind="skill", invocation="model", skill_sha256="s3"),
    ev("e3", "prompt.submitted", "2026-11-27T08:02:00Z", skill="fcc-wf-previs", skill_kind="workflow", invocation="explicit",
       command="fcc-core:fcc-wf-previs", chars=40, prompt="SECRET PLOT TEXT"),
    ev("e5", "skill.invoked", "2026-11-27T08:05:00Z", skill="fcc-editing", skill_kind="skill", invocation="model"),
    ev("e4", "skill.invoked", "2026-11-27T08:03:00Z", skill="fcc-previs-spatial", skill_kind="skill", invocation="model"),
    ev("e4", "skill.invoked", "2026-11-27T08:03:00Z", skill="fcc-previs-spatial", skill_kind="skill", invocation="model"),
    ev("e6", "session.started", "2026-11-27T08:06:00Z", start_source="compact"),
    ev("e7", "agent.requested", "2026-11-27T08:07:00Z", packet="001.2-plan-2", tool_use_id="tu-rev"),
    ev("e8", "agent.stopped", "2026-11-27T08:09:00Z", packet="001.2-plan-2", agent_id="abc"),
    ev("e9", "gate.denied", "2026-11-27T08:10:00Z", gate="PROTECTED-PATH", tool="Edit"),
    ev("e10", "prompt.submitted", "2026-11-27T08:11:00Z", chars=300, origin="system"),
]


@pytest.fixture()
def con(tmp_path):
    c = db.connect(tmp_path / "a.db")
    yield c
    c.close()


@pytest.fixture()
def proj(tmp_path, monkeypatch):
    root = write_project(tmp_path / "film", events=EVENTS)
    monkeypatch.setenv("OPENMONTAGE_FCC_PROJECTS", str(root))
    return root


def test_migration_is_additive(con):
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"attempt", "charge", "activity", "decision", "fcc_event", "fcc_defect", "claude_usage"} <= names
    assert con.execute("SELECT 1 FROM schema_migrations WHERE name='0006_fcc_professional.sql'").fetchone()


def test_ingestion_is_idempotent_and_deduplicates_events(con, proj):
    out1 = fcc.collect(con)
    n = con.execute("SELECT COUNT(*) FROM fcc_event").fetchone()[0]
    assert n == 10 and out1["events"] == 10                       # e4 twice in the spool → once
    fcc.collect(con)
    assert con.execute("SELECT COUNT(*) FROM fcc_event").fetchone()[0] == 10
    con.execute("DELETE FROM ingest_state WHERE source='fcc_events'")  # full replay
    fcc.collect(con)
    assert con.execute("SELECT COUNT(*) FROM fcc_event").fetchone()[0] == 10
    for t, k in (("fcc_review", 2), ("fcc_decision", 2), ("fcc_correction", 4)):
        assert con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == k


def test_malformed_unknown_and_partial_lines(con, proj):
    sp = proj / ".fcc/telemetry/events.jsonl"
    with sp.open("a") as fh:
        fh.write("{not json\n")
        fh.write(json.dumps({"schema": "other@9", "event_id": "x"}) + "\n")
        fh.write(json.dumps({"schema": "fcc.event@1", "type": "skill.invoked"}) + "\n")   # no id / ts
        fh.write(json.dumps(ev("late", "skill.invoked", "2026-11-27T09:00:00Z", skill="fcc-directing"))[:40])  # being written
    fcc.collect(con)
    probs = [r[0] for r in con.execute("SELECT problem FROM fcc_ingest_issue WHERE source='fcc_events' ORDER BY id")]
    assert probs == ["malformed JSON", "unsupported schema other@9", "missing fields ['event_id', 'ts']"]
    assert not con.execute("SELECT 1 FROM fcc_event WHERE event_id='late'").fetchone()
    with sp.open("a") as fh:                                      # the writer finishes the line
        fh.write(json.dumps(ev("late", "skill.invoked", "2026-11-27T09:00:00Z", skill="fcc-directing"))[40:] + "\n")
    fcc.collect(con)
    assert con.execute("SELECT 1 FROM fcc_event WHERE event_id='late'").fetchone()
    assert con.execute("SELECT COUNT(*) FROM fcc_ingest_issue WHERE source='fcc_events'").fetchone()[0] == 3  # not re-added


def test_sensitive_fields_are_never_stored(con, proj):
    fcc.collect(con)
    dump = "\n".join(r[0] for r in con.execute("SELECT payload_json FROM fcc_event"))
    assert "SECRET PLOT TEXT" not in dump and '"prompt"' not in dump


def test_one_broken_source_does_not_block_the_others(con, proj, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk error")
    monkeypatch.setattr(fcc, "_reviews", boom)
    out = fcc.collect(con)
    assert out.get("reviews_error") == 1 and out["events"] == 10 and out["state"] > 0
    assert con.execute("SELECT problem FROM fcc_ingest_issue WHERE source='fcc_reviews'").fetchone()[0].startswith("RuntimeError")
    monkeypatch.undo()
    monkeypatch.setenv("OPENMONTAGE_FCC_PROJECTS", str(proj))
    fcc.collect(con)                                              # recovery: the next run ingests the reviews
    assert con.execute("SELECT COUNT(*) FROM fcc_review").fetchone()[0] == 2


def test_defects_are_deduplicated_and_classified(con, proj):
    fcc.collect(con)
    d = {r["title"]: dict(r) for r in con.execute("SELECT * FROM fcc_defect")}
    bag = d["Prop outside the frustum"]
    assert bag["n_detections"] == 2 and bag["max_class"] == "F1"   # two reviewers, one defect (item + rule)
    assert bag["classification"] == "acted_on" and bag["decision_key"]   # decision D-CAM cites it; no validation yet
    assert d["D-L has two panels instead of three"]["classification"] == "false_positive"
    assert d["Probe reports PASS against its own data"]["classification"] == "unresolved"   # T2 still open
    assert d["Thin headroom"]["classification"] == "recommendation"
    assert d["Entering from behind the lens is intended"]["classification"] == "intentional"
    assert d["prefer 85 mm"]["classification"] == "subjective"
    author = [r for r in d.values() if r["detection_stage"] == "author_or_validator"]
    assert sorted(r["correction_key"].split(":")[1] for r in author) == ["T9", "X1"]
    rep = R.defects(con)
    assert rep["by_classification"] == {"acted_on": 1, "false_positive": 1, "unresolved": 3, "recommendation": 1,
                                        "intentional": 1, "subjective": 1}


def test_detection_before_paid_generation(con, proj):
    fcc.collect(con)
    assert {r[0] for r in con.execute("SELECT detected_before_paid FROM fcc_defect")} == {None}   # nothing paid yet
    assert R.defects(con)["detected_before_paid"]["no_paid_attempt_yet"] == 4   # not counted as prevention
    uid = db.ensure_unit(con, "u01")
    db.upsert_attempt(con, "kling:x", provider="kling", op_type="video", unit_id=uid, clip="001.2",
                      started_at="2026-11-25T11:00:00Z", status="REJECTED", source="test")
    fcc.collect(con)
    by = {r[0]: r[1] for r in con.execute("SELECT title, detected_before_paid FROM fcc_defect WHERE max_class='F1'")}
    assert by["Prop outside the frustum"] == 1                     # first seen 10:00, paid attempt at 11:00
    late = con.execute("SELECT detected_before_paid FROM fcc_defect WHERE title='Prop outside the frustum'").fetchone()[0]
    assert late == 1
    # an author-found defect has no detection time: its first observation (now) is after the attempt → unknown
    t9 = con.execute("SELECT detected_before_paid, first_detected_at FROM fcc_defect WHERE correction_key LIKE '%:T9'").fetchone()
    assert tuple(t9) == (None, None)


def test_correction_lifecycle_and_success_needs_evidence(con, proj, tmp_path):
    fcc.collect(con)
    t2 = dict(con.execute("SELECT * FROM fcc_correction WHERE correction_id='T2'").fetchone())
    assert t2["outcome"] == "open" and t2["attempts"] == 3
    write_project(proj, state_corr_status="revalidated", events=EVENTS)
    fcc.collect(con)
    t2 = dict(con.execute("SELECT * FROM fcc_correction WHERE correction_id='T2'").fetchone())
    assert t2["outcome"] == "confirmed" and t2["outcome_basis"] == "recorded"
    sts = [r[0] for r in con.execute("SELECT status FROM fcc_correction_status WHERE natural_key LIKE '%:T2' ORDER BY status")]
    assert sts == ["open", "revalidated"]
    assert fcc.correction_outcome({"status": "closed", "note": "applied the fix"}) == ("unconfirmed", "derived")
    assert fcc.correction_outcome({"status": "applied"})[0] == "open"
    c = R.corrections(con)
    assert c["by_outcome"] == {"no_defect": 1, "confirmed": 1, "failed": 1, "open": 1}
    assert con.execute("SELECT problem FROM fcc_ingest_issue WHERE source='fcc_state_quality'").fetchone()[0].startswith(
        "correction X1: origin 'missing-reference'")
    assert c["confirmed_rate"] == 0.5


def test_interventions_required_vs_avoidable(con, proj):
    fcc.collect(con)
    rows = {r["ref"] or r["kind"]: dict(r) for r in con.execute("SELECT * FROM fcc_intervention")}
    assert rows["Q1"]["classification"] == "avoidable"            # a production question sent to a director
    assert rows["Q9"]["classification"] == "required" and rows["Q9"]["reason"] == "budget authorization"
    assert rows["DLG-1"]["classification"] == "required"
    assert "DLG-2" not in rows                                     # unsigned: not an owner action
    assert rows["owner_instruction"]["classification"] == "unclassified"
    a = R.autonomy(con)
    assert a["routine_decisions_autonomous"]["value"] == round(2 / 3, 3)
    assert a["owner_prompts"] == 1                                 # e3; the injected e10 is not the owner
    retro = retro_fcc.build(con)
    assert any(i["area"] == "unnecessary escalations" and "Q1" in i["finding"] for i in retro["items"])


def test_routing_coverage_versions_and_ordering(con, proj):
    fcc.collect(con)
    r = R.routing(con)
    ex = [x for x in r["executions"] if x["workflow"] == "fcc-wf-previs"][0]
    cov = ex["coverage"]
    assert ex["invocation"] == "explicit"
    assert cov["invoked_in_window"] == ["fcc-previs-spatial"]       # e4 at 08:03 is ordered by time, not file position
    assert cov["loaded_earlier_in_session"] == ["fcc-directing"]
    assert cov["missing"] == ["fcc-cinematography"] and cov["coverage"] == round(2 / 3, 3)
    assert cov["not_required_invoked"] == ["fcc-editing"]
    assert ex["compaction_in_window"] is True
    assert r["observable_missed"] == [{"skill": "fcc-cinematography", "times": 1}]


def test_new_skill_version_between_runs(con, proj, tmp_path):
    fcc.collect(con)
    (proj / ".fcc/runtime/skills_manifest.json").write_text(json.dumps(manifest(LIB2, previs_sha="p2")))
    with (proj / ".fcc/telemetry/events.jsonl").open("a") as fh:
        fh.write(json.dumps(ev("v2s", "session.started", "2026-11-28T08:00:00Z", session="S2", library_sha256=LIB2)) + "\n")
        fh.write(json.dumps(ev("v2a", "skill.invoked", "2026-11-28T08:01:00Z", session="S2", library_sha256=LIB2,
                               skill="fcc-wf-previs", skill_kind="workflow", invocation="model", skill_sha256="p2")) + "\n")
    fcc.collect(con)
    v = R.versions(con)["versions"]
    assert [x["library_sha256"] for x in v] == [LIB1[:12], LIB2[:12]]
    sk = {s["skill"]: s for s in R.skills(con)["skills"]}
    assert sk["fcc-wf-previs"]["versions"] == ["p2"]                # explicit invocation (e3) carries no sha
    assert con.execute("SELECT COUNT(DISTINCT library_sha256) FROM fcc_skill_version").fetchone()[0] == 2


def write_transcripts(d: Path) -> None:
    d.mkdir(parents=True)
    msg = lambda mid, ts, out, skill=None: {"type": "assistant", "timestamp": ts, "attributionSkill": skill,  # noqa: E731
                                            "message": {"id": mid, "model": "claude-opus-5-5",
                                                        "usage": {"input_tokens": 10, "output_tokens": out,
                                                                  "cache_read_input_tokens": 100,
                                                                  "cache_creation_input_tokens": 5}}}
    main = [msg("m1", "2026-11-27T08:01:00Z", 50, "fcc-core:fcc-wf-previs")] * 3 + [msg("m2", "2026-11-27T08:02:00Z", 20)]
    (d / "S1.jsonl").write_text("".join(json.dumps(x) + "\n" for x in main))
    # a resumed session re-writes earlier messages under the new session file: they must not count twice
    (d / "S1b.jsonl").write_text("".join(json.dumps(x) + "\n" for x in main + [msg("m3", "2026-11-27T09:00:00Z", 7)]))
    (d / "S1" / "subagents").mkdir(parents=True)
    (d / "S1/subagents/agent-abc.jsonl").write_text(json.dumps(msg("r1", "2026-11-27T08:08:00Z", 300)) + "\n")


def test_token_accounting_resume_subagents_and_missing_usage(con, proj, tmp_path):
    t = tmp_path / "transcripts"
    write_transcripts(t)
    claude.collect_usage(con, root=t, since="2000-01-01")
    claude.collect_usage(con, root=t, since="2000-01-01")          # rerun: nothing new
    assert tuple(con.execute("SELECT COUNT(*), SUM(output_tokens) FROM claude_usage WHERE agent_file IS NULL").fetchone()) == (3, 77)
    assert tuple(con.execute("SELECT agent_file, output_tokens FROM claude_usage WHERE agent_file IS NOT NULL").fetchone()) == ("agent-abc", 300)
    fcc.collect(con)
    tk = R.tokens(con)
    main = {s["session_id"]: s for s in tk["sessions"]}
    assert main["S1"]["out"] == 70 and main["S1"]["messages"] == 2   # m1 once (×3 blocks), m2; subagent not included
    assert tk["subagents"][0]["out"] == 300
    assert tk["sessions_without_usage"] == []
    rv = {r["packet"]: r for r in R.reviews(con)["reviews"]}
    assert rv["001.2-plan-2"]["tokens_out"] == 300 and rv["001.2-plan-2"]["tokens_basis"] == "actual"
    assert tk["api_equivalent_cost"]["available"] is False


def test_session_without_token_telemetry_is_reported(con, proj):
    fcc.collect(con)
    tk = R.tokens(con)
    assert tk["sessions_without_usage"] == ["S1"] and tk["sessions"] == []


def test_gates_rejected_operation_and_resumption(con, proj):
    fcc.collect(con)
    g = R.gates(con)
    assert g["denied"] == 1 and g["by_category"] == {"financial_authorization": 1, "allowed": 1}
    assert g["resumed_after_correction"][0]["gate"] == "G-AUTH"
    assert g["all_denials_by_hook"] == [{"gate": "PROTECTED-PATH", "tool": "Edit", "n": 1}]


def test_costs_come_from_openmontage_accounting(con, proj):
    uid = db.ensure_unit(con, "u01")
    a1 = db.upsert_attempt(con, "kling:a1", provider="kling", op_type="video", unit_id=uid, clip="001.2",
                           started_at="2026-11-28T08:00:00Z", status="REJECTED", source="t")
    a2 = db.upsert_attempt(con, "kling:a2", provider="kling", op_type="video", unit_id=uid, clip="p02-001.2",  # Kling naming
                           started_at="2026-11-28T09:00:00Z", status="ACCEPTED", source="t")
    db.set_charge(con, a1, "kling_credits", 35, "actual")
    db.set_charge(con, a2, "kling_credits", 50, "actual")
    old = db.upsert_attempt(con, "kling:old", provider="kling", op_type="video", unit_id=uid, clip="001.1",
                            started_at="2026-11-20T08:00:00Z", status="ACCEPTED", source="t", historical=1)
    db.set_charge(con, old, "kling_credits", 40, "actual")
    fcc.collect(con)
    e = R.economics(con)
    u = [x for x in e["units"] if x["fcc_unit"] == "u01_p02/001.2"][0]
    assert (u["attempts"], u["accepted_clips"], u["credits"], u["rejected_credits"], u["credits_per_accepted_clip"]) == (2, 1, 85, 35, 85.0)
    sim = db.upsert_attempt(con, "kling:sim", provider="kling", op_type="video", unit_id=uid, clip="p02-SIM-001.2",
                            started_at="2026-11-28T10:00:00Z", status="COMPLETED", source="t")
    db.set_charge(con, sim, "kling_credits", 35, "actual")
    e = R.economics(con)
    s = [x for x in e["units"] if x["fcc_unit"] == "u01_p02/SIM-001.2"][0]      # no FCC record, same segment
    assert (s["attempts"], s["credits"]) == (1, 35)
    assert e["baseline"]["before_fcc"]["video_attempts"] == 1 and e["baseline"]["since_fcc"]["attempts_per_accepted"] == 3.0
    assert con.execute("SELECT COUNT(*) FROM fcc_event WHERE ts < '2026-11-25'").fetchone()[0] == 0   # nothing invented


def test_fcc_unit_mapping_and_clip_aliases():
    a, clip = fcc.attribution("u01_p02/001.2")
    assert (a.unit, a.shot, clip) == ("u01", "001", "001.2")
    assert fcc.clip_aliases("u01_p02/001.2") == ["001.2", "p02-001.2"]
    assert fcc.attribution("u01_p02/SIM-001.2")[1] == "SIM-001.2" and fcc.attribution("SC-12/S03")[0].unit is None
    assert fcc.attribution("u01_p02/006.3-007.4")[0].shot is None        # a range is not mapped to a shot


def test_project_isolation(con, tmp_path, monkeypatch):
    a = write_project(tmp_path / "a", events=EVENTS)
    b = write_project(tmp_path / "b", events=[ev("b1", "skill.invoked", "2026-11-27T08:00:00Z", session="SB",
                                                  skill="fcc-editing", skill_kind="skill", invocation="model")])
    monkeypatch.setenv("OPENMONTAGE_FCC_PROJECTS", f"{a}:{b}")
    fcc.collect(con)
    pa, pb = [r[0] for r in con.execute("SELECT id FROM fcc_project ORDER BY id")]
    assert {s["skill"] for s in R.skills(con, pb)["skills"]} == {"fcc-editing"}
    assert "fcc-wf-previs" in {s["skill"] for s in R.skills(con, pa)["skills"]}
    assert R.decisions(con, pb)["count"] == 2 and R.decisions(con)["count"] == 4


def test_api_views_and_retrospective(con, proj):
    fcc.collect(con)
    allv = api.fcc_all(con)
    assert set(allv) == set(api.FCC_VIEWS)
    assert api.fcc(con, "nope") is None
    o = allv["overview"]
    assert o["decisions"] == 2 and o["reviews"]["count"] == 2 and o["gates"]["denied"] == 1
    assert allv["workflows"]["completion"]["available"] is False   # unavailable measurements are explicit
    md = retro_fcc.markdown(retro_fcc.build(con))
    assert "Routing" in md and "fcc-cinematography" in md and "Not measurable yet" in md


def test_http_api(con, proj, tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from lib.prod_analytics import server
    fcc.collect(con)
    real, dbp = db.connect, tmp_path / "a.db"
    monkeypatch.setattr(db, "connect", lambda path=None: real(dbp))   # the server opens its own connection per request
    monkeypatch.setattr(server, "ensure_built", lambda: None)
    client = TestClient(server.make_app())
    r = client.get("/api/fcc")
    assert r.status_code == 200 and r.json()["overview"]["decisions"] == 2
    assert client.get("/api/fcc/defects").json()["by_classification"]["false_positive"] == 1
    assert client.get("/api/fcc/unknown").status_code == 404
    assert client.get("/api/fcc/retrospective").json()["items"]


def test_later_passing_review_confirms_an_applied_correction(con, tmp_path, monkeypatch):
    """A correction left at 'applied' is confirmed by a later review of the same unit that passes the finding's
    dimension and does not repeat it (seen live: 001.2-plan-5 F3 → plan-6 PASS)."""
    root = write_project(tmp_path / "f", events=EVENTS)
    import yaml
    sp = root / "parts/u01_p02/state/production.yaml"
    st = yaml.safe_load(sp.read_text())
    st["open_corrections"].append({"id": "P5", "unit": "u01_p02/001.2", "origin": "blocking", "artifact": "overlay",
                                   "finding": "review 001.2-plan-1 continuity F3: D-L has two panels", "correction": "x",
                                   "status": "applied"})
    st["open_corrections"] = [c for c in st["open_corrections"] if c["id"] != "S1"]
    sp.write_text(yaml.safe_dump(st))
    (root / "reviews/001.2-plan-3.md").write_text("PACKET: 001.2-plan-3\n## Dimension: continuity — PASS\nVERDICT: PASS\n")
    (root / "reviews/001.2-plan-3.json").write_text(json.dumps({"schema": "fcc.review_record@1", "packet": "001.2-plan-3",
        "unit": "u01_p02/001.2", "verdict": "PASS", "blocking": 0, "captured_at": "2026-11-26T09:00:00Z",
        "record": "reviews/001.2-plan-3.md", "record_sha256": "z"}))
    monkeypatch.setenv("OPENMONTAGE_FCC_PROJECTS", str(root))
    fcc.collect(con)
    c = dict(con.execute("SELECT outcome, outcome_basis FROM fcc_correction WHERE correction_id='P5'").fetchone())
    assert c == {"outcome": "confirmed", "outcome_basis": "derived: later review 001.2-plan-3 passes the dimension"}
    d = con.execute("SELECT classification FROM fcc_defect WHERE title='D-L has two panels instead of three'").fetchone()[0]
    assert d == "confirmed"


# ----------------------------------------------------------------------- independent review findings (A, B, C)

def _spool(root: Path, events: list[dict]) -> None:
    with (root / ".fcc/telemetry/events.jsonl").open("a") as fh:
        for e in events:
            fh.write(json.dumps(e) + "\n")


def test_a2_review_duration_from_request_to_stop(con, proj):
    fcc.collect(con)
    r = [x for x in R.reviews(con)["reviews"] if x["packet"] == "001.2-plan-2"][0]
    assert r["duration_s"] == 120.0 and r["duration_basis"] == "actual (hook events)"   # e7 08:07 → e8 08:09


def test_a3_required_subworkflow_counts_and_a5_denied_calls_do_not(con, tmp_path, monkeypatch):
    m = manifest(LIB1)
    m["skills"]["fcc-wf-shot"] = {"kind": "workflow", "version": "1", "sha256": "w", "requires_mode": "all",
                                  "requires": ["fcc-directing", "fcc-wf-review"]}
    m["skills"]["fcc-wf-review"] = {"kind": "workflow", "version": "1", "sha256": "r", "requires": [], "requires_mode": "all"}
    root = write_project(tmp_path / "f", events=[
        ev("a", "skill.invoked", "2020-01-01T08:00:00Z", skill="fcc-wf-shot", skill_kind="workflow", invocation="model"),
        ev("b", "skill.invoked", "2020-01-01T08:01:00Z", skill="fcc-directing", skill_kind="skill", invocation="model", denied=True),
        ev("c", "skill.invoked", "2020-01-01T08:02:00Z", skill="fcc-wf-review", skill_kind="workflow", invocation="model")])
    (root / ".fcc/runtime/skills_manifest.json").write_text(json.dumps(m))
    monkeypatch.setenv("OPENMONTAGE_FCC_PROJECTS", str(root))
    fcc.collect(con)
    ex = [x for x in R.routing(con)["executions"] if x["workflow"] == "fcc-wf-shot"][0]
    assert ex["coverage"]["invoked_in_window"] == ["fcc-wf-review"]          # the sub-workflow belongs to the window
    assert ex["coverage"]["missing"] == ["fcc-directing"]                   # the denied call is not an invocation
    assert ex["complete"] is True                                           # the session is long over


def test_a4_open_window_is_incomplete_and_not_a_miss(con, tmp_path, monkeypatch):
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    root = write_project(tmp_path / "f", events=[
        ev("a", "skill.invoked", now, session="LIVE", skill="fcc-wf-previs", skill_kind="workflow", invocation="model")])
    monkeypatch.setenv("OPENMONTAGE_FCC_PROJECTS", str(root))
    fcc.collect(con)
    r = R.routing(con)
    assert r["executions"][0]["complete"] is False and r["incomplete_executions"] == 1
    assert r["required_coverage"] is None and r["observable_missed"] == []


def test_a6_two_corrections_one_defect_best_outcome(con, tmp_path, monkeypatch):
    import yaml
    root = write_project(tmp_path / "f", events=EVENTS)
    sp = root / "parts/u01_p02/state/production.yaml"
    st = yaml.safe_load(sp.read_text())
    st["open_corrections"] = [
        {"id": "X1", "unit": "u01_p02/001.2", "origin": "camera-placement", "artifact": "a", "correction": "c",
         "finding": "review 001.2-plan-2 framing F1: prop outside the frustum", "status": "failed"},
        {"id": "X2", "unit": "u01_p02/001.2", "origin": "camera-placement", "artifact": "a", "correction": "c",
         "finding": "review 001.2-plan-2 framing F1: prop outside the frustum", "status": "revalidated"}]
    sp.write_text(yaml.safe_dump(st))
    monkeypatch.setenv("OPENMONTAGE_FCC_PROJECTS", str(root))
    fcc.collect(con)
    bag = dict(con.execute("SELECT * FROM fcc_defect WHERE title='Prop outside the frustum'").fetchone())
    assert bag["classification"] == "confirmed" and set(bag["correction_key"].split(",")) == {f"{bag['fcc_project_id']}:X1", f"{bag['fcc_project_id']}:X2"}
    assert con.execute("SELECT COUNT(*) FROM fcc_defect WHERE detection_stage='author_or_validator'").fetchone()[0] == 0


def test_a8_no_free_text_success_heuristics():
    assert fcc.correction_outcome({"status": "closed", "note": "camera re-solved and verified; no defect remains"}) == ("unconfirmed", "derived")
    assert fcc.correction_outcome({"status": "closed", "note": "re-probe did not pass; closed"}) == ("unconfirmed", "derived")
    assert fcc.correction_outcome({"status": "closed", "note": "No defect: three panels exist"}) == ("no_defect", "inferred")
    assert fcc.correction_outcome({"status": "closed", "resolution": "no-defect"}) == ("no_defect", "recorded")


def test_a9_install_time_falls_back_to_the_earliest_record(con, tmp_path, monkeypatch):
    root = write_project(tmp_path / "f", events=EVENTS)
    (root / ".fcc/install.json").write_text(json.dumps({"runtime_version": "0.2.0"}))     # no installed_at
    monkeypatch.setenv("OPENMONTAGE_FCC_PROJECTS", str(root))
    fcc.collect(con)
    p = dict(con.execute("SELECT installed_at, installed_at_basis FROM fcc_project").fetchone())
    assert p == {"installed_at": "2026-11-25T10:00:00Z", "installed_at_basis": "derived (earliest FilmCrewCodex record)"}


def test_a12_denials_without_unit_are_not_called_repeated(con, proj):
    with (proj / "state/gates.jsonl").open("a") as fh:
        for i in range(3):
            fh.write(json.dumps({"at": f"2026-11-27T11:0{i}:00Z", "allowed": False, "gate": "G-ENTRY", "unit": "",
                                 "capability": "", "input_sha256": str(i)}) + "\n")
    fcc.collect(con)
    g = R.gates(con)
    assert g["by_gate"]["G-ENTRY"] == 3 and g["repeated"] == []


def test_a13_unknown_credits_and_simulated_attempts(con, proj):
    uid = db.ensure_unit(con, "u01")
    db.upsert_attempt(con, "kling:u", provider="kling", op_type="video", unit_id=uid, clip="p02-001.2",
                      started_at="2026-11-28T08:00:00Z", status="ACCEPTED", source="t")          # no charge row
    sim = db.upsert_attempt(con, "kling:fake-1", provider="kling", external_id="fake-1", op_type="video", unit_id=uid,
                            clip="p02-001.2", started_at="2026-11-28T09:00:00Z", status="COMPLETED", source="t")
    db.set_charge(con, sim, "kling_credits", 35, "actual")
    fcc.collect(con)
    u = [x for x in R.economics(con)["units"] if x["fcc_unit"] == "u01_p02/001.2"][0]
    assert (u["attempts"], u["credits"], u["credits_unknown_attempts"], u["credits_per_accepted_clip"]) == (1, 0, 1, None)
    assert (u["simulated_attempts"], u["simulated_credits"]) == (1, 35)
    b = R.baseline(con)["since_fcc"]
    assert b["video_attempts"] == 1 and b["credits_unknown_attempts"] == 1 and b["credits_per_accepted"] is None


def test_a14_a15_a16_times_and_removed_records(con, proj):
    import yaml
    with (proj / "state/gates.jsonl").open("a") as fh:
        fh.write(json.dumps({"at": "yesterday", "allowed": False, "gate": "G-AUTH"}) + "\n")
    fcc.collect(con)
    assert con.execute("SELECT COUNT(*) FROM fcc_ingest_issue WHERE source='fcc_gates'").fetchone()[0] == 1
    q1 = con.execute("SELECT at FROM fcc_intervention WHERE ref='Q1'").fetchone()[0]
    assert q1 is None                                                        # no date recorded: none invented
    sp = proj / "parts/u01_p02/state/production.yaml"
    st = yaml.safe_load(sp.read_text())
    st["open_corrections"] = [c for c in st["open_corrections"] if c["id"] != "T2"]
    st["open_questions"] = []
    sp.write_text(yaml.safe_dump(st))
    fcc.collect(con)
    assert con.execute("SELECT removed FROM fcc_correction WHERE correction_id='T2'").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM fcc_intervention WHERE kind='escalation' AND removed=1").fetchone()[0] == 2


def test_b3_one_bad_record_is_skipped_not_fatal(con, proj):
    import yaml
    _spool(proj, [ev("x1", "skill.invoked", "2026-11-27T12:00:00Z", session={"bad": "object"}, skill="fcc-directing"),
                  ev("x2", "skill.invoked", "2026-11-27T12:01:00Z", skill="fcc-editing", skill_kind="skill")])
    sp = proj / "parts/u01_p02/state/production.yaml"
    st = yaml.safe_load(sp.read_text())
    st["open_corrections"].append({"id": "BAD", "unit": ["a", "b"], "origin": "technical-execution", "status": "open"})
    sp.write_text(yaml.safe_dump(st))
    out = fcc.collect(con)
    assert "events_error" not in out and "state_error" not in out
    assert con.execute("SELECT 1 FROM fcc_event WHERE event_id='x2'").fetchone()                # later events ingest
    assert con.execute("SELECT session_id FROM fcc_event WHERE event_id='x1'").fetchone()[0] == '{"bad": "object"}'
    assert con.execute("SELECT COUNT(*) FROM fcc_correction").fetchone()[0] == 5               # the others too


def test_b5_replaced_spool_is_read_again(con, proj):
    fcc.collect(con)
    sp = proj / ".fcc/telemetry/events.jsonl"
    sp.unlink()
    # recreated with other content, longer than the stored offset (a content-identical file reusing the inode is
    # indistinguishable and harmless: event ids deduplicate)
    sp.write_text("".join(json.dumps(ev(f"r{i}", "skill.invoked", "2026-11-28T07:00:00Z", skill="fcc-directing")) + "\n"
                          for i in range(40)))
    _spool(proj, [ev("new1", "skill.invoked", "2026-11-28T08:00:00Z", skill="fcc-directing", skill_kind="skill")])
    fcc.collect(con)
    assert con.execute("SELECT 1 FROM fcc_event WHERE event_id='new1'").fetchone()
    assert con.execute("SELECT COUNT(*) FROM fcc_ingest_issue WHERE problem LIKE 'log replaced%'").fetchone()[0] == 1


def test_c4_fcc_records_do_not_create_units_or_shots(con, proj):
    before = (con.execute("SELECT COUNT(*) FROM unit").fetchone()[0], con.execute("SELECT COUNT(*) FROM shot").fetchone()[0])
    fcc.collect(con)
    assert (con.execute("SELECT COUNT(*) FROM unit").fetchone()[0], con.execute("SELECT COUNT(*) FROM shot").fetchone()[0]) == before


def test_a_multi_unit_owner_approval_keeps_the_units_it_covered(con, proj):
    """FCC ADR-0031: one signature for a batch is one owner action that records every unit it covered."""
    own = proj / ".fcc/owner/approvals"
    own.mkdir(parents=True, exist_ok=True)
    units = ["u01_p02/006.1A", "u01_p02/001.2"]
    (own / "APR-BATCH.json").write_text(json.dumps({
        "type": "approval", "id": "APR-BATCH", "issued_at": "2026-11-27T09:30:00Z", "statement": "p02 start frames",
        "subject": {"units": units, "kind": "reference_frame"},
        "artifacts": [{"path": f"frames/{u[-5:]}.png", "sha256": "0" * 64, "unit": u} for u in units]}))
    (own / "APR-BATCH.json.sig").write_text("sig")
    (own / "APR-ONE.json").write_text(json.dumps({
        "type": "approval", "id": "APR-ONE", "issued_at": "2026-11-27T09:31:00Z", "statement": "one frame",
        "subject": {"unit": "u01_p02/006.3", "kind": "reference_frame"}, "artifacts": []}))
    (own / "APR-ONE.json.sig").write_text("sig")
    fcc.collect(con)
    rows = {r["ref"]: dict(r) for r in con.execute("SELECT * FROM fcc_intervention WHERE kind='owner_record'")}
    assert json.loads(rows["APR-BATCH"]["fcc_units"]) == units and rows["APR-BATCH"]["fcc_unit"] is None
    assert rows["APR-BATCH"]["reason"] == "reference approval (owner lock mode)"
    assert rows["APR-ONE"]["fcc_unit"] == "u01_p02/006.3"
    assert json.loads(rows["APR-ONE"]["fcc_units"]) == ["u01_p02/006.3"]
    assert sum(1 for r in rows.values() if r["ref"] == "APR-BATCH") == 1      # one owner action, one row
