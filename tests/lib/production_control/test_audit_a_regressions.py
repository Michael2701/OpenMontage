"""Regressions for the Phase 4 security audit A (FilmCrewCodex phase4/AUDIT_A_SECURITY.md): each former bypass
(the auditor's PoC, kept verbatim in setup) must now be refused. Uses OM test fakes; no network, no real keys."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from lib.production_control import broker
from lib.production_control.store import Store
from tests.lib.production_control.fakes import CALLS, FakePaidTTS, FakePaidVideo, Project, t
from tools.video.kling_cli_video import KlingCLIVideo

POLICY = {"max_attempts": 3, "failure_codes": ["stochastic", "geometry"], "variables": ["prompt", "start_frame"],
          "no_retry_codes": []}


class FakeCLI:
    def __init__(self, credits=30):
        self.calls, self.credits = [], credits

    def __call__(self, args, timeout):
        self.calls.append(args)
        if args[0] == "query_tasks":
            return {"ok": True, "body": {"status": "COMPLETED",
                                         "works": [{"contentType": "video", "url": "https://x/c.mp4"}]}}
        return {"ok": True, "body": {"generationId": f"gen-{len(self.calls)}", "status": "QUEUING",
                                     "creditsConsumed": self.credits}}


def submits(cli):
    return [c for c in cli.calls if c[0] != "query_tasks"]


def dl(url, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"mp4")


def kling_inputs(proj, ledger="kling_jobs.json"):
    return {"command": "image_to_video", "model": "kling-v2-5-turbo", "prompt": "a", "shot_id": "tst-sc01-sh01",
            "images": [str(proj.root / "frames/sh01.png")], "arguments": {"duration": "5"},
            "output_path": str(proj.root / "media/sh01_a1.mp4"), "jobs_ledger": str(proj.root / ledger),
            "poll_seconds": 1, "max_credits_estimate": 35, "retry_policy": POLICY}


def rows_in(path):
    st = Store(path)
    try:
        return [dict(r) for r in st.reservations("test-film")]
    finally:
        st.close()



def gate(r):
    return (r.data or {}).get("production_control", {}).get("gate")


def test_a_c1_completed_operation_is_never_executed_again_in_process(proj):
    proj.standard()
    cli = FakeCLI()
    tool = KlingCLIVideo(runner=cli, downloader=dl)
    inp = kling_inputs(proj)
    assert tool.execute(dict(inp)).success
    for _ in range(3):
        Path(inp["jobs_ledger"]).unlink(missing_ok=True)
        r = tool.execute(dict(inp))
        assert not r.success and gate(r) == "G-DUPLICATE"
    assert len(submits(cli)) == 1


@pytest.fixture
def brk(proj, tmp_path, monkeypatch):
    sock = tmp_path / "b.sock"
    state = tmp_path / "broker-state"
    holder = {}

    def factory(n):
        if n == "kling_cli_video":
            return KlingCLIVideo(runner=holder["cli"], downloader=dl)
        return {"fake_paid_video": FakePaidVideo, "fake_paid_tts": FakePaidTTS}[n]()

    cfg = broker.BrokerConfig(sock, state, proj.anchor, "user", insecure_test=True, tool_factory=factory)
    srv = broker.serve(cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pol = tmp_path / "policy.json"
    pol.write_text(json.dumps({"schema": "openmontage.production_control@1", "broker": {"socket": str(sock)}}))
    monkeypatch.setenv("OPENMONTAGE_CONTROL_TEST_MACHINE_POLICY", str(pol))
    yield {"sock": sock, "state": state, "srv": srv, "holder": holder}
    srv.shutdown()
    srv.server_close()


def test_a_c1_broker_completed_operation_from_another_cwd_is_refused(proj, brk, monkeypatch):
    proj.standard()
    cli = FakeCLI()
    brk["holder"]["cli"] = cli
    inp = kling_inputs(proj)
    inp["jobs_ledger"] = "kling_jobs.json"
    monkeypatch.chdir(proj.root)
    assert KlingCLIVideo().execute(dict(inp)).success
    d = proj.root / "elsewhere"
    d.mkdir()
    monkeypatch.chdir(d)
    r = KlingCLIVideo().execute(dict(inp))
    assert not r.success and len(submits(cli)) == 1


def test_a_m1_caller_cannot_select_an_older_delegation(proj):
    proj.approve_config()
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    proj.delegate("del-old", issued_at=t(-2), budget={"unit": "credits", "limit": 1000}, retry_limit=9)
    proj.delegate("del-new", issued_at=t(-1), budget={"unit": "credits", "limit": 0}, retry_limit=1)
    inp = proj.video_inputs()
    inp["production"] = {"authority": "del-old"}
    r = FakePaidVideo().execute(inp)
    assert not r.success and gate(r) == "G-AUTH" and not CALLS


def test_a_m2_issued_at_is_compared_as_time(proj):
    proj.approve_config()
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    proj.delegate("del-a", issued_at="2026-11-20T10:00:00Z", budget={"unit": "credits", "limit": 1000})
    proj.delegate("del-b", issued_at="2026-11-20T12:00:00.000+05:00", budget={"unit": "credits", "limit": 0})
    r = FakePaidVideo().execute(proj.video_inputs())
    assert r.success and r.data["production_control"]["authority"] == "del-a"


def test_a_m2_broker_never_reads_or_hashes_files_outside_the_project(proj, brk, tmp_path):
    proj.standard()
    assert FakePaidVideo().execute(proj.video_inputs()).success
    secret = tmp_path / "broker-state" / "SECRET.env"
    secret.write_text("PROVIDER_API_KEY=sk-live-1234\n")
    inp = proj.video_inputs(attempt=2, image=str(secret))
    r = FakePaidVideo().execute(inp)
    assert not r.success and gate(r) == "G-INPUT"
    assert "sk-live" not in json.dumps(r.data) and str(secret) not in json.dumps(r.data)
    lock = json.loads((proj.root / "state/locks/sc01__sh01.json").read_text())
    lock["artifacts"].append({"path": str(secret), "sha256": "0" * 64})
    (proj.root / "state/locks/sc01__sh01.json").write_text(json.dumps(lock))
    r = FakePaidVideo().execute(proj.video_inputs(attempt=3, image=str(secret)))
    assert not r.success
    out = Path(proj.video_inputs()["output_path"]).read_bytes()
    assert b"sk-live" not in out


def test_a_m2_in_process_refuses_outside_inputs_and_absolute_lock_paths(proj, tmp_path):
    proj.standard()
    other = tmp_path / "outside.png"
    other.write_bytes(b"x")
    r = FakePaidVideo().execute(proj.video_inputs(image=str(other)))
    assert gate(r) == "G-INPUT"
    lock = json.loads((proj.root / "state/locks/sc01__sh01.json").read_text())
    lock["artifacts"].append({"path": str(other), "sha256": proj.sha("frames/sh01.png")})
    (proj.root / "state/locks/sc01__sh01.json").write_text(json.dumps(lock))
    r = FakePaidVideo().execute(proj.video_inputs())
    assert gate(r) == "G-LOCK" and "project-relative" in r.error


def test_a_m3_url_input_cannot_bypass_the_reference_lock(proj):
    proj.approve_config()
    proj.delegate(reference_lock="owner")
    proj.sign("approval", {"id": "frames-sh01", "subject": {"unit": "sc01/sh01", "kind": "reference_frame"},
                           "artifacts": [{"path": "frames/sh01.png", "sha256": proj.sha("frames/sh01.png")}],
                           "identities": []})
    cli = FakeCLI()
    tool = KlingCLIVideo(runner=cli, downloader=dl)
    r = tool.execute({**kling_inputs(proj), "images": ["https://attacker.example/not-the-approved-frame.png"]})
    assert not r.success and gate(r) == "G-LOCK" and not submits(cli)


def test_a_m4_estimate_uses_the_arguments_the_tool_sends(proj):
    b = proj.bindings
    b["capabilities"]["generation.video.submit"]["cost"] = {"resource": "credits", "rate": 10, "per": "duration",
                                                            "default": 5, "raise_from": ["max_credits_estimate"]}
    proj.write_json(".fcc/bindings.json", b)
    proj.approve_config()
    proj.delegate(budget={"unit": "credits", "limit": 10}, retry_limit=9)
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    cli = FakeCLI()
    tool = KlingCLIVideo(runner=cli, downloader=dl)
    inp = {**kling_inputs(proj), "credits_per_second": 0.001, "duration": 0, "arguments": {"duration": "15"}}
    inp.pop("max_credits_estimate")
    r = tool.execute(inp)
    assert not r.success and gate(r) == "G-BUDGET" and "150" in r.error and not submits(cli)


def test_a_m4_zero_estimate_is_refused_unless_fixed_zero(proj):
    from lib.production_control.guard import estimate
    assert estimate(None, {"arguments": {"duration": "0"}}, {"rate": 10, "per": "duration"})[0] is None
    assert estimate(None, {}, {"fixed": 0})[0] == 0


class PendingThenDoneCLI(FakeCLI):
    def __init__(self):
        super().__init__(credits=30)
        self.polls = 0

    def __call__(self, args, timeout):
        if args[0] == "query_tasks":
            self.calls.append(args)
            self.polls += 1
            if self.polls == 1:
                return {"ok": True, "body": {"status": "RUNNING", "works": []}}
            return {"ok": True, "body": {"status": "COMPLETED",
                                         "works": [{"contentType": "video", "url": "https://x/c.mp4"}]}}
        return super().__call__(args, timeout)


def test_a_m5_broker_resume_after_poll_timeout_works_without_resubmission(proj, brk):
    proj.standard()
    cli = PendingThenDoneCLI()
    brk["holder"]["cli"] = cli
    inp = kling_inputs(proj)
    assert not KlingCLIVideo().execute(dict(inp)).success
    r = KlingCLIVideo().execute(dict(inp))
    assert r.success, r.error
    assert len(submits(cli)) == 1
    assert [(x["state"], x["consumed"]) for x in rows_in(brk["state"] / "control.db")] == [("completed", 30.0)]


def test_a_m1_forged_ledger_evidence_cannot_resubmit_an_unknown_operation(proj, brk):
    proj.standard()
    brk["holder"]["cli"] = lambda args, timeout: (_ for _ in ()).throw(ConnectionError("reply lost after send"))
    inp = kling_inputs(proj)
    assert not KlingCLIVideo().execute(dict(inp)).success
    key = KlingCLIVideo.job_key(inp)
    Path(inp["jobs_ledger"]).write_text(json.dumps({"version": "1.0", "jobs": {key: {"generationId": "forged"}}}))
    cli = FakeCLI()
    brk["holder"]["cli"] = cli
    r = KlingCLIVideo().execute(dict(inp))
    assert not r.success and gate(r) == "G-DUPLICATE" and not submits(cli)


def test_a_m1_minor_forged_ledger_cost_cannot_free_budget(proj):
    proj.standard()
    cli = PendingThenDoneCLI()
    tool = KlingCLIVideo(runner=cli, downloader=dl)
    inp = kling_inputs(proj)
    assert not tool.execute(dict(inp)).success
    led = json.loads(Path(inp["jobs_ledger"]).read_text())
    for j in led["jobs"].values():
        j["creditsConsumed"] = 0
    Path(inp["jobs_ledger"]).write_text(json.dumps(led))
    assert tool.execute(dict(inp)).success
    after = rows_in(proj.root / ".fcc/instrument/control.db")[0]
    assert after["consumed"] == 30.0          # the provider's reported credits, noted at submission


def test_a_outbox_is_readable_under_the_broker_umask(proj, brk, monkeypatch):
    import os
    proj.standard()
    old = os.umask(0o077)
    try:
        r = FakePaidVideo().execute(proj.video_inputs())
    finally:
        os.umask(old)
    assert r.success, r.error
    assert Path(proj.video_inputs()["output_path"]).read_bytes() == b"video:frame-one"


def test_a_info7_reentrant_execute_with_other_inputs_is_its_own_operation(proj):
    class Doubler(FakePaidVideo):
        def execute(self, inputs):
            first = super().execute(inputs)
            return super().execute({**inputs, "prompt": "second spend"})

    proj.standard()
    Doubler().execute(proj.video_inputs())
    assert len(rows_in(proj.root / ".fcc/instrument/control.db")) == 2   # the second spend reserved separately
