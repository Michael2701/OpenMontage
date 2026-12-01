"""One owner approval covering many units (FCC ADR-0031): subject.units + artifacts tagged with their unit.
Each unit is locked with only its own files; the newest approval covering a unit wins, single or multi."""
from __future__ import annotations

import json

import pytest

from lib.production_control import contract
from lib.production_control.contract import canonical_json, sha256_bytes
from tests.lib.production_control.fakes import CALLS, FakePaidVideo, t

SH1, SH2, SH3 = "sc01/sh01", "sc01/sh02", "sc01/sh03"


def gate(res) -> str:
    return (res.data or {}).get("production_control", {}).get("gate", "")


def _multi(proj, rid, files_by_unit, issued=None, kind="reference_frame"):
    arts = [{"path": f, "sha256": proj.sha(f), "unit": u} for u, fs in files_by_unit.items() for f in fs]
    return proj.sign("approval", {"id": rid, "issued_at": issued or t(-0.5),
                                  "subject": {"units": list(files_by_unit), "kind": kind},
                                  "artifacts": arts, "identities": []})


def _single(proj, rid, unit, files, issued):
    return proj.sign("approval", {"id": rid, "issued_at": issued, "subject": {"unit": unit, "kind": "reference_frame"},
                                  "artifacts": [{"path": f, "sha256": proj.sha(f)} for f in files],
                                  "identities": []})


def run(proj, shot, attempt, **kw):
    return FakePaidVideo().execute(proj.video_inputs(shot, attempt=attempt, **kw))


@pytest.fixture
def owner_mode(proj):
    proj.approve_config()
    proj.delegate(reference_lock="owner", budget={"unit": "credits", "limit": 1000}, retry_limit=5)
    return proj


def test_each_unit_is_locked_with_only_its_own_files(owner_mode):
    proj = owner_mode
    _multi(proj, "frames-batch", {SH1: ["frames/sh01.png"], SH2: ["frames/sh02.png"]})
    assert run(proj, "sh01", 1).success and run(proj, "sh02", 1).success
    # sh02's frame is in the record but not under sh01: sh01 may not consume it
    r = run(proj, "sh01", 2, image=str(proj.root / "frames/sh02.png"))
    assert not r.success and gate(r) == "G-LOCK" and "not covered by the lock" in r.error


def test_a_unit_not_listed_gets_nothing(owner_mode):
    proj = owner_mode
    (proj.root / "frames/sh03.png").write_bytes(b"frame-three")
    _multi(proj, "frames-batch", {SH1: ["frames/sh01.png"], SH2: ["frames/sh02.png"]})
    r = run(proj, "sh03", 1)
    assert gate(r) == "G-LOCK" and "no signed owner approval of the inputs of sc01/sh03" in r.error and not CALLS


def test_a_changed_file_makes_only_its_unit_stale(owner_mode):
    proj = owner_mode
    _multi(proj, "frames-batch", {SH1: ["frames/sh01.png"], SH2: ["frames/sh02.png"]})
    (proj.root / "frames/sh02.png").write_bytes(b"agent repaint")
    r = run(proj, "sh02", 1)
    assert gate(r) == "G-LOCK" and "frames/sh02.png changed after it was locked" in r.error
    assert run(proj, "sh01", 1).success


def test_newest_wins_across_single_and_multi_records(owner_mode):
    proj = owner_mode
    _single(proj, "sh01-old", SH1, ["frames/sh01.png"], t(-0.9))
    _multi(proj, "frames-batch", {SH1: ["frames/sh01.png"], SH2: ["frames/sh02.png"]}, t(-0.6))
    (proj.root / "frames/sh01.png").write_bytes(b"frame-one-v2")
    r = run(proj, "sh01", 1)                                # the batch governs sh01 now: its hash is stale
    assert gate(r) == "G-LOCK" and "frames/sh01.png changed" in r.error
    _single(proj, "sh01-new", SH1, ["frames/sh01.png"], t(-0.3))
    assert run(proj, "sh01", 2).success                    # a newer single-unit record supersedes the batch for sh01
    assert run(proj, "sh02", 1).success                    # ... and only for sh01


def _review(proj, unit, files):
    p = proj.root / ".fcc/ledger/reviews.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
    rec = proj.root / f"reviews/{unit.replace('/', '_')}.md"
    rec.parent.mkdir(exist_ok=True)
    rec.write_text("VERDICT: PASS")
    e = {"unit": unit, "record": str(rec.relative_to(proj.root)), "record_sha256": proj.sha(str(rec.relative_to(proj.root))),
         "artifacts": [{"path": f, "sha256": proj.sha(f)} for f in files], "verdict": "PASS", "blocking": 0,
         "seq": len(lines) + 1, "prev": lines[-1]["hash"] if lines else "0" * 64}
    e["hash"] = sha256_bytes(canonical_json(e))
    with open(p, "a") as fh:
        fh.write(json.dumps(e) + "\n")


def test_review_is_checked_per_unit_with_that_units_files(proj):
    proj.approve_config()
    proj.delegate(reference_lock="owner", require_review=True, budget={"unit": "credits", "limit": 1000})
    _multi(proj, "frames-batch", {SH1: ["frames/sh01.png"], SH2: ["frames/sh02.png"]})
    _review(proj, SH1, ["frames/sh01.png"])               # covers sh01's file only, not the whole record
    assert run(proj, "sh01", 1).success
    r = run(proj, "sh02", 1)
    assert gate(r) == "G-REVIEW"


def test_authorizing_multi_unit_approval_shares_its_budget_and_counts_attempts_per_unit(proj):
    """The approval is the authority: one budget for the batch (video costs 40), attempts per unit."""
    proj.approve_config()
    (proj.root / "frames/sh03.png").write_bytes(b"frame-three")
    shots = ("sh01", "sh02", "sh03")
    proj.sign("approval", {"id": "clips", "issued_at": t(-0.4),
                           "subject": {"units": [f"sc01/{x}" for x in shots], "kind": "inputs"},
                           "artifacts": [{"path": f"frames/{x}.png", "sha256": proj.sha(f"frames/{x}.png"),
                                          "unit": f"sc01/{x}"} for x in shots],
                           "identities": [], "authorizes": ["generation.video.submit"],
                           "budget": {"unit": "credits", "limit": 80}, "retry_limit": 1})
    assert run(proj, "sh01", 1).success
    r = run(proj, "sh01", 2)
    assert gate(r) == "G-RETRY" and "1 of 1" in r.error               # attempts per unit
    assert run(proj, "sh02", 1).success                                # sh02 has its own attempt: 80/80 used
    r = run(proj, "sh03", 1)
    assert gate(r) == "G-BUDGET" and not r.success                     # the budget is shared by the batch
    (proj.root / "frames/sh04.png").write_bytes(b"frame-four")
    assert gate(run(proj, "sh04", 1)) == "G-AUTH"                      # not listed: no authority


def test_a_hybrid_record_is_invalid_and_locks_nothing(owner_mode):
    """subject.unit next to subject.units would be read by an older guard as a single-unit record locking sh01 with
    every artifact; it is refused."""
    proj = owner_mode
    proj.sign("approval", {"id": "hybrid", "subject": {"unit": SH1, "units": [SH1, SH2], "kind": "reference_frame"},
                           "artifacts": [{"path": "frames/sh01.png", "sha256": proj.sha("frames/sh01.png"), "unit": SH1},
                                         {"path": "frames/sh02.png", "sha256": proj.sha("frames/sh02.png"), "unit": SH2}],
                           "identities": []})
    r = run(proj, "sh01", 1)
    assert gate(r) == "G-LOCK" and "no signed owner approval" in r.error and not CALLS


def test_two_input_approvals_at_the_same_instant_are_ambiguous(owner_mode):
    proj = owner_mode
    _single(proj, "sh01-a", SH1, ["frames/sh01.png"], t(-0.5))
    _multi(proj, "frames-batch", {SH1: ["frames/sh01.png"], SH2: ["frames/sh02.png"]}, t(-0.5))
    r = run(proj, "sh01", 1)
    assert gate(r) == "G-LOCK" and "same instant" in r.error


def test_a_revoked_newest_input_approval_refuses_without_fallback(owner_mode):
    proj = owner_mode
    _single(proj, "sh01-old", SH1, ["frames/sh01.png"], t(-0.9))
    _multi(proj, "frames-batch", {SH1: ["frames/sh01.png"], SH2: ["frames/sh02.png"]}, t(-0.6))
    proj.sign("revocation", {"id": "rev-batch", "revokes": ["frames-batch"]})
    r = run(proj, "sh01", 1)
    assert gate(r) == "G-LOCK" and "frames-batch" in r.error and "revoked" in r.error


S = "sc01/sh01"


@pytest.mark.parametrize("subject,arts,msg", [
    ({"units": [S, "sc01/sh02"], "kind": "inputs"}, [{"unit": S}], "units without an artifact: sc01/sh02"),
    ({"units": [S], "kind": "inputs"}, [{}], "must carry a unit from subject.units"),
    ({"units": [S], "kind": "inputs"}, [{"unit": "sc01/sh09"}], "must carry a unit from subject.units"),
    ({"units": [], "kind": "inputs"}, [{"unit": S}], "subject.units must be a non-empty list"),
    ({"units": [S, S], "kind": "inputs"}, [{"unit": S}], "lists a unit twice"),
    ({"units": [S], "unit": "sc01/sh02", "kind": "inputs"}, [{"unit": S}], "mutually exclusive"),
    ({"units": [S], "unit": S, "kind": "inputs"}, [{"unit": S}], "mutually exclusive"),
    ({"units": ["sc01/*"], "kind": "inputs"}, [{"unit": "sc01/*"}], "exact units, not patterns"),
    ({"units": ["sc01/sh0?"], "kind": "inputs"}, [{"unit": "sc01/sh0?"}], "exact units, not patterns"),
    ({"units": ["sc01/sh[12]"], "kind": "inputs"}, [{"unit": "sc01/sh[12]"}], "exact units, not patterns"),
    ({"kind": "inputs"}, [{}], "subject must be {unit, kind} or {units, kind}"),
])
def test_multi_unit_validation_errors(subject, arts, msg):
    rec = {"type": "approval", "schema": "fcc.approval@1", "id": "a1", "project_id": "test-film", "principal": "owner",
           "issued_at": t(-1), "subject": subject, "statement": "x",
           "artifacts": [{"path": "frames/a.png", "sha256": "0" * 64, **a} for a in arts]}
    probs = contract.validate_structure("approval", rec)
    assert any(msg in p for p in probs), probs


def test_invalid_multi_unit_record_is_ignored_not_crashing(owner_mode):
    proj = owner_mode
    proj.sign("approval", {"id": "bad-batch", "subject": {"units": [SH1, SH2], "kind": "reference_frame"},
                           "artifacts": [{"path": "frames/sh01.png", "sha256": proj.sha("frames/sh01.png"), "unit": SH1}],
                           "identities": []})
    r = run(proj, "sh01", 1)
    assert gate(r) == "G-LOCK" and not r.success
