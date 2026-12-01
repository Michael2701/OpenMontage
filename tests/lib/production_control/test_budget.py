"""Brief §15 'Budget': exact/insufficient budget, concurrency, failures, cancellation, interruption, duplicates,
retry exhaustion, reconciliation, ledger tampering, non-video operations."""
from __future__ import annotations

import json
import multiprocessing as mpc
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lib.production_control.store import Store
from tests.lib.production_control.fakes import CALLS, FakePaidTTS, FakePaidVideo, t

OM_ROOT = Path(__file__).resolve().parents[3]


def gate(res) -> str:
    return (res.data or {}).get("production_control", {}).get("gate", "")


def rows(proj):
    st = Store(proj.root / ".fcc/instrument/control.db")
    try:
        return [dict(r) for r in st.reservations("test-film")]
    finally:
        st.close()


def test_exact_budget_then_insufficient(proj):
    proj.approve_config()
    proj.delegate(budget={"unit": "credits", "limit": 80}, retry_limit=5)
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    assert FakePaidVideo().execute(proj.video_inputs(attempt=1)).success      # 40
    assert FakePaidVideo().execute(proj.video_inputs(attempt=2)).success      # 80 == limit: allowed
    r = FakePaidVideo().execute(proj.video_inputs(attempt=3))
    assert not r.success and gate(r) == "G-BUDGET" and len(CALLS) == 2


def test_caller_estimate_can_raise_but_never_lower_the_reservation(proj):
    proj.standard()
    FakePaidVideo().execute(proj.video_inputs(attempt=1, max_credits_estimate=1))
    FakePaidVideo().execute(proj.video_inputs(attempt=2, max_credits_estimate=55))
    est = [r["estimate"] for r in rows(proj)]
    assert est == [40.0, 55.0]


def test_actual_cost_reconciles_the_reservation(proj):
    proj.standard()
    FakePaidVideo.actual = 25.0
    assert FakePaidVideo().execute(proj.video_inputs(attempt=1)).success
    r = rows(proj)[0]
    assert r["state"] == "completed" and r["consumed"] == 25.0 and r["actual"] == 25.0


def test_failed_submission_stays_charged(proj):
    proj.standard()
    FakePaidVideo.mode = "fail"
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success
    row = rows(proj)[0]
    assert row["state"] == "failed" and row["consumed"] == 40.0


def test_presubmit_refusal_releases_the_reservation(proj):
    proj.standard()
    FakePaidVideo.mode = "presubmit_refusal"
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success
    row = rows(proj)[0]
    assert row["state"] == "released" and row["consumed"] == 0.0
    FakePaidVideo.mode = "ok"
    assert FakePaidVideo().execute(proj.video_inputs()).success   # same key may run again after a release
    assert [x["state"] for x in rows(proj)] == ["completed"]


def test_interrupted_execution_is_unknown_and_never_retried_automatically(proj):
    proj.standard()
    FakePaidVideo.mode = "raise"
    with pytest.raises(TimeoutError):
        FakePaidVideo().execute(proj.video_inputs())
    assert rows(proj)[0]["state"] == "unknown"
    FakePaidVideo.mode = "ok"
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and gate(r) == "G-DUPLICATE" and "never retried automatically" in r.error
    assert len(CALLS) == 1


def test_killed_process_leaves_a_reserved_operation_that_blocks_duplicates(proj, tmp_path):
    """A process dies inside the provider call (SIGKILL): no settle runs; the reservation stays and is charged."""
    proj.standard()
    code = (f"import os,sys; sys.path.insert(0,{str(OM_ROOT)!r});"
            "from tests.lib.production_control.fakes import FakePaidVideo;"
            "import tests.lib.production_control.fakes as f;"
            "f.CALLS=type('L',(list,),{'append':lambda self,x: os._exit(9)})();"
            f"FakePaidVideo().execute({proj.video_inputs()!r})")
    p = subprocess.run([sys.executable, "-c", code], cwd=str(OM_ROOT), capture_output=True, text=True, timeout=120)
    assert p.returncode == 9, p.stderr
    row = rows(proj)[0]
    assert row["state"] == "reserved" and row["consumed"] == 40.0
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and gate(r) == "G-DUPLICATE"


def test_duplicate_completed_request_is_not_executed_twice(proj):
    proj.standard()
    assert FakePaidVideo().execute(proj.video_inputs()).success
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and gate(r) == "G-DUPLICATE" and len(CALLS) == 1


def test_retry_exhaustion(proj):
    proj.standard()   # retry_limit 2, budget 100
    assert FakePaidVideo().execute(proj.video_inputs(attempt=1)).success
    FakePaidVideo.mode = "fail"
    assert not FakePaidVideo().execute(proj.video_inputs(attempt=2)).success
    FakePaidVideo.mode = "ok"
    r = FakePaidVideo().execute(proj.video_inputs(attempt=3))
    assert not r.success and gate(r) == "G-RETRY"


def test_reconcile_can_only_charge_release_needs_owner_signature(proj):
    from lib.production_control.__main__ import main

    proj.standard()
    FakePaidVideo.mode = "raise"
    with pytest.raises(TimeoutError):
        FakePaidVideo().execute(proj.video_inputs())
    op = rows(proj)[0]["op_id"]
    assert main(["release", op, "--project", str(proj.root)]) == 2          # no owner reconciliation record
    assert rows(proj)[0]["state"] == "unknown"
    assert main(["reconcile", op, "--project", str(proj.root)]) == 0        # caller may only charge
    assert rows(proj)[0]["state"] == "failed" and rows(proj)[0]["consumed"] == 40.0
    proj.sign("approval", {"id": "rec-1", "subject": {"unit": "sc01/sh01", "kind": "reconciliation"},
                           "artifacts": [{"path": "frames/sh01.png", "sha256": proj.sha("frames/sh01.png")}],
                           "releases": [op]})
    assert main(["release", op, "--project", str(proj.root)]) == 0
    assert rows(proj)[0]["state"] == "released" and rows(proj)[0]["consumed"] == 0.0


def test_agent_forged_reconciliation_is_refused(proj):
    from lib.production_control.__main__ import main

    proj.standard()
    FakePaidVideo.mode = "fail"
    FakePaidVideo().execute(proj.video_inputs())
    op = rows(proj)[0]["op_id"]
    proj.sign("approval", {"id": "rec-agent", "subject": {"unit": "sc01/sh01", "kind": "reconciliation"},
                           "artifacts": [{"path": "frames/sh01.png", "sha256": proj.sha("frames/sh01.png")}],
                           "releases": [op]}, key=proj.agent_key)
    assert main(["release", op, "--project", str(proj.root)]) == 2


def _worker(args):
    root, inputs, q = args
    os.environ["OPENMONTAGE_CONTROL_INSECURE_TEST"] = "1"
    from tests.lib.production_control.fakes import FakePaidVideo as F
    r = F().execute(inputs)
    q.put(bool(r.success))


def test_concurrent_reservations_cannot_overspend(proj):
    proj.approve_config()
    proj.delegate(budget={"unit": "credits", "limit": 120}, retry_limit=50)
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    ctx = mpc.get_context("fork")
    q = ctx.Queue()
    procs = [ctx.Process(target=_worker, args=((proj.root, proj.video_inputs(attempt=i), q),)) for i in range(1, 9)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    oks = [q.get(timeout=5) for _ in procs]
    assert sum(oks) == 3                      # 3 × 40 = 120; the other 5 are refused
    assert sum(r["consumed"] for r in rows(proj)) == 120.0


def test_ledger_truncation_in_process_mode_is_detected_by_store_identity(proj):
    """In-process mode is tamper-EVIDENT only: deleting the store resets accounting but changes its identity,
    which every reservation and analytics record carries. The broker test shows the protected variant."""
    proj.standard()
    assert FakePaidVideo().execute(proj.video_inputs(attempt=1)).success
    st = Store(proj.root / ".fcc/instrument/control.db")
    sid = st.store_id
    st.close()
    for f in (proj.root / ".fcc/instrument").glob("control.db*"):
        f.unlink()
    st = Store(proj.root / ".fcc/instrument/control.db")
    assert st.store_id != sid
    st.close()


def test_non_video_operation_uses_its_own_resource_budget(proj):
    proj.approve_config()
    proj.delegate(budgets=[{"unit": "credits", "limit": 100}, {"unit": "usd", "limit": 0.6,
                                                               "operations": ["generation.audio.voice"]}])
    inputs = {"text": "hello", "output_path": str(proj.root / "media/line1.mp3"),
              "production": {"unit": "sc01/sh01"}}
    r = FakePaidTTS().execute(dict(inputs))
    assert r.success, r.error
    row = rows(proj)[0]
    assert row["resource"] == "usd" and row["consumed"] == pytest.approx(0.3)   # actual cost_usd reconciled
    inputs["text"] = "second line"
    r = FakePaidTTS().execute(dict(inputs))                # 0.3 + estimate 0.5 > 0.6
    assert not r.success and gate(r) == "G-BUDGET"


def test_non_video_operation_without_a_budget_for_its_resource_is_refused(proj):
    proj.approve_config()
    proj.delegate()      # credits only
    r = FakePaidTTS().execute({"text": "x", "output_path": str(proj.root / "m.mp3"),
                               "production": {"unit": "sc01/sh01"}})
    assert not r.success and gate(r) == "G-BUDGET" and "usd" in r.error


def test_settled_operations_are_emitted_to_analytics(proj, tmp_path):
    proj.standard()
    FakePaidVideo.actual = 22
    assert FakePaidVideo().execute(proj.video_inputs()).success
    lines = [json.loads(x) for x in (tmp_path / "analytics/ops.jsonl").read_text().splitlines()]
    assert lines[-1]["status"] == "COMPLETED" and lines[-1]["fcc"]["unit"] == "sc01/sh01"


def test_no_analytics_target_means_no_emission(proj, tmp_path, monkeypatch):
    monkeypatch.delenv("OM_ANALYTICS_OPS")
    monkeypatch.setenv("OPENMONTAGE_PROJECTS_DIR", str(tmp_path / "noprojects"))
    proj.standard()
    assert FakePaidVideo().execute(proj.video_inputs()).success
    assert not (tmp_path / "analytics/ops.jsonl").exists()
