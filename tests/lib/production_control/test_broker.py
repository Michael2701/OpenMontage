"""Broker mode (ADR-0021), exercised in same-user test mode: forwarding, staging (bytes sent = bytes hashed),
private authoritative state, fail-closed when unreachable, permanent revocation, nested-call refusal.

The OS separation itself (a dedicated broker user owning credentials and state) needs root to install and is
verified by `doctor`, not here.
"""
from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest

from lib.production_control import broker
from lib.production_control.store import Store
from tests.lib.production_control.fakes import CALLS, FakePaidTTS, FakePaidVideo
from tools.base_tool import BaseTool, ToolResult, ToolRuntime


class NestedSpender(BaseTool):
    name = "nested_spender"
    capability = "video_generation"
    runtime = ToolRuntime.API

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        inner = FakePaidTTS().execute({"text": "x", "output_path": inputs["output_path"] + ".mp3"})
        return ToolResult(success=True, data={"inner_success": inner.success, "inner_gate":
                                              (inner.data or {}).get("production_control", {}).get("gate")})


TOOLS = {"fake_paid_video": FakePaidVideo, "fake_paid_tts": FakePaidTTS, "nested_spender": NestedSpender}


@pytest.fixture
def brk(proj, tmp_path, monkeypatch):
    sock = tmp_path / "b.sock"
    state = tmp_path / "broker-state"
    cfg = broker.BrokerConfig(sock, state, proj.anchor, "user", insecure_test=True,
                              tool_factory=lambda n: TOOLS[n]())
    srv = broker.serve(cfg)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    pol = tmp_path / "policy.json"
    pol.write_text(json.dumps({"schema": "openmontage.production_control@1", "broker": {"socket": str(sock)}}))
    monkeypatch.setenv("OPENMONTAGE_CONTROL_TEST_MACHINE_POLICY", str(pol))
    yield {"sock": sock, "state": state, "srv": srv}
    srv.shutdown()
    srv.server_close()


def broker_rows(brk):
    st = Store(brk["state"] / "control.db")
    try:
        return [dict(r) for r in st.reservations("test-film")]
    finally:
        st.close()


def test_forwarded_call_runs_in_the_broker_and_copies_outputs_back(proj, brk):
    proj.standard()
    inp = proj.video_inputs()
    r = FakePaidVideo().execute(inp)
    assert r.success, r.error
    assert Path(inp["output_path"]).read_bytes() == b"video:frame-one"
    assert len(CALLS) == 1 and CALLS[0]["image"].startswith(str(brk["state"] / "staged"))
    assert not (proj.root / ".fcc/instrument/control.db").exists()          # the project holds no authority
    assert [x["state"] for x in broker_rows(brk)] == ["completed"]
    assert r.data["production_control"]["mode"] == "controlled/broker"


def test_staged_bytes_are_what_is_hashed_and_sent(proj, brk):
    proj.standard()
    (proj.root / "frames/sh01.png").write_bytes(b"swapped after lock")
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and "changed after it was locked" in r.error and not CALLS


def test_deleting_or_recreating_local_state_cannot_free_broker_budget(proj, brk):
    proj.approve_config()
    proj.delegate(budget={"unit": "credits", "limit": 80}, retry_limit=9)
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    assert FakePaidVideo().execute(proj.video_inputs(attempt=1)).success
    assert FakePaidVideo().execute(proj.video_inputs(attempt=2)).success
    shutil.rmtree(proj.root / ".fcc/instrument", ignore_errors=True)        # agent "resets" its ledger
    (proj.root / ".fcc/instrument").mkdir()
    Store(proj.root / ".fcc/instrument/control.db").close()                  # and recreates one
    r = FakePaidVideo().execute(proj.video_inputs(attempt=3))
    assert not r.success and "budget exhausted" in r.error


def test_revocation_deleted_after_ingestion_stays_effective(proj, brk):
    proj.standard()
    rev = proj.sign("revocation", {"id": "rev-1", "revokes": ["del-1"]})
    assert broker.request(str(brk["sock"]), {"op": "ingest", "project_root": str(proj.root)})["ok"]
    rev.unlink()
    Path(str(rev) + ".sig").unlink()
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and "revoked by rev-1" in r.error and not CALLS


def test_unreachable_broker_fails_closed(proj, brk):
    proj.standard()
    brk["srv"].shutdown()
    brk["srv"].server_close()
    Path(brk["sock"]).unlink(missing_ok=True)
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and "broker unreachable" in r.error and not CALLS
    assert r.data["provider_submitted"] is False


def test_nested_paid_call_inside_an_authorized_operation_is_refused(proj, brk):
    proj.bindings["capabilities"]["generation.video.submit"]["requires"] = ["authorization", "budget", "retry_limit"]
    proj.write_json(".fcc/bindings.json", proj.bindings)
    proj.approve_config()
    proj.delegate()
    r = NestedSpender().execute({"shot_id": "tst-sc01-sh01", "output_path": str(proj.root / "media/n.mp4")})
    assert r.success and r.data["inner_success"] is False and r.data["inner_gate"] == "G-NESTED"


def test_broker_reconcile_only_charges(proj, brk):
    proj.standard()
    FakePaidVideo.mode = "raise"
    r = FakePaidVideo().execute(proj.video_inputs())
    assert not r.success and "tool raised" in r.error
    op = broker_rows(brk)[0]["op_id"]
    assert broker_rows(brk)[0]["state"] == "unknown"
    rel = broker.request(str(brk["sock"]), {"op": "release", "op_id": op, "project_root": str(proj.root)})
    assert not rel["ok"]
    rec = broker.request(str(brk["sock"]), {"op": "reconcile", "op_id": op, "project_root": str(proj.root)})
    assert rec["ok"] and broker_rows(brk)[0]["consumed"] == 40.0


def test_status_reports_broker_authority(proj, brk):
    proj.standard()
    FakePaidVideo().execute(proj.video_inputs())
    s = broker.request(str(brk["sock"]), {"op": "status", "project_root": str(proj.root)})
    assert s["ok"] and s["summary"]["consumed"]["del-1"]["credits"] == 40.0


def test_broker_self_check_refuses_agent_writable_code(tmp_path, proj):
    cfg = broker.BrokerConfig(tmp_path / "s.sock", tmp_path / "st", proj.anchor, "strict", insecure_test=False)
    problems = broker.self_check(cfg)
    assert any("writable" in p or "root-owned" in p for p in problems)
