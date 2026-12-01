"""Brief §15 'Asset integrity' at the execution boundary, plus review and consent requirements."""
from __future__ import annotations

import json

from lib.production_control.contract import canonical_json, sha256_bytes
from tests.lib.production_control.fakes import CALLS, FakePaidVideo, t


def gate(res) -> str:
    return (res.data or {}).get("production_control", {}).get("gate", "")


def test_unchanged_locked_inputs_pass(proj):
    proj.standard()
    assert FakePaidVideo().execute(proj.video_inputs()).success


def test_modified_reference_frame_after_lock_is_refused(proj):
    proj.standard()
    (proj.root / "frames/sh01.png").write_bytes(b"repainted")
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and gate(r) == "G-LOCK" and "changed after it was locked" in r.error and not CALLS


def test_changed_generation_spec_invalidates_the_lock(proj):
    proj.standard()
    (proj.root / "specs/sh01.gen.json").write_text('{"prompt": "b"}')
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and "specs/sh01.gen.json" in r.error


def test_replaced_blender_scene_and_camera_spec_invalidate(proj):
    (proj.root / "previs").mkdir()
    (proj.root / "previs/set.blend").write_bytes(b"BLENDER-v1")
    (proj.root / "previs/cam_sh01.json").write_text('{"focal_mm": 35}')
    proj.approve_config()
    proj.delegate()
    proj.lock("sc01/sh01", ["frames/sh01.png", "previs/set.blend", "previs/cam_sh01.json"], [])
    assert FakePaidVideo().execute(proj.video_inputs(attempt=1)).success
    (proj.root / "previs/set.blend").write_bytes(b"BLENDER-v2")
    assert gate(FakePaidVideo().execute(proj.video_inputs(attempt=2))) == "G-LOCK"
    (proj.root / "previs/set.blend").write_bytes(b"BLENDER-v1")
    (proj.root / "previs/cam_sh01.json").write_text('{"focal_mm": 50}')
    assert gate(FakePaidVideo().execute(proj.video_inputs(attempt=2))) == "G-LOCK"


def test_input_not_covered_by_the_lock_is_refused(proj):
    proj.standard()
    r = FakePaidVideo().execute(proj.video_inputs(image=str(proj.root / "frames/sh02.png")))
    assert not r.success and "not covered by the lock" in r.error and "frames/sh02.png" in r.error


def test_owner_lock_mode_requires_signed_frame_approval_and_tracks_bytes(proj):
    proj.approve_config()
    proj.delegate(reference_lock="owner")
    r = FakePaidVideo().execute(proj.video_inputs())
    assert gate(r) == "G-LOCK" and "signed owner approval" in r.error
    proj.sign("approval", {"id": "frame-sh01", "subject": {"unit": "sc01/sh01", "kind": "reference_frame"},
                           "artifacts": [{"path": "frames/sh01.png", "sha256": proj.sha("frames/sh01.png")}],
                           "identities": []})
    assert FakePaidVideo().execute(proj.video_inputs(attempt=1)).success
    (proj.root / "frames/sh01.png").write_bytes(b"agent repaint")
    assert gate(FakePaidVideo().execute(proj.video_inputs(attempt=2))) == "G-LOCK"


def test_legitimate_upstream_correction_recovers_with_a_new_lock(proj):
    proj.standard()
    (proj.root / "frames/sh01.png").write_bytes(b"corrected frame")
    assert gate(FakePaidVideo().execute(proj.video_inputs())) == "G-LOCK"
    proj.lock("sc01/sh01", ["frames/sh01.png", "specs/sh01.gen.json"], [])   # re-validated and re-locked
    assert FakePaidVideo().execute(proj.video_inputs()).success


def _review_ledger(proj, entries):
    prev = "0" * 64
    lines = []
    for n, e in enumerate(entries, 1):
        e = dict(e, seq=n, prev=prev)
        e["hash"] = sha256_bytes(canonical_json(e))
        prev = e["hash"]
        lines.append(json.dumps(e))
    p = proj.root / ".fcc/ledger/reviews.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n")


def test_required_review_must_pass_for_the_current_locked_bytes(proj):
    proj.approve_config()
    proj.delegate(require_review=True)
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    assert gate(FakePaidVideo().execute(proj.video_inputs())) == "G-REVIEW"
    rec = proj.root / "reviews/r1.md"
    rec.parent.mkdir()
    rec.write_text("VERDICT: PASS")
    entry = {"unit": "sc01/sh01", "record": "reviews/r1.md", "record_sha256": proj.sha("reviews/r1.md"),
             "artifacts": [{"path": "frames/sh01.png", "sha256": proj.sha("frames/sh01.png")}],
             "verdict": "PASS", "blocking": 0}
    _review_ledger(proj, [entry])
    assert FakePaidVideo().execute(proj.video_inputs(attempt=1)).success
    # the frame changes and is re-locked: the old review is stale
    (proj.root / "frames/sh01.png").write_bytes(b"new")
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    r = FakePaidVideo().execute(proj.video_inputs(attempt=2))
    assert gate(r) == "G-REVIEW" and "no captured independent review PASS" in r.error


def test_edited_review_ledger_is_refused(proj):
    proj.approve_config()
    proj.delegate(require_review=True)
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    (proj.root / ".fcc/ledger").mkdir(parents=True)
    (proj.root / ".fcc/ledger/reviews.jsonl").write_text(json.dumps(
        {"seq": 1, "prev": "0" * 64, "hash": "f" * 64, "unit": "sc01/sh01", "verdict": "PASS", "blocking": 0}) + "\n")
    r = FakePaidVideo().execute(proj.video_inputs())
    assert gate(r) == "G-REVIEW" and "integrity" in r.error


def test_consent_required_for_declared_identities(proj):
    proj.approve_config()
    proj.delegate()
    proj.lock("sc01/sh01", ["frames/sh01.png"])            # identities not declared
    assert gate(FakePaidVideo().execute(proj.video_inputs())) == "G-CONSENT"
    proj.lock("sc01/sh01", ["frames/sh01.png"], ["actor-anna"])
    r = FakePaidVideo().execute(proj.video_inputs())
    assert gate(r) == "G-CONSENT" and "actor-anna" in r.error
    proj.sign("consent", {"id": "cons-anna", "identity": "actor-anna", "uses": ["generation.video.submit"]})
    assert FakePaidVideo().execute(proj.video_inputs()).success
