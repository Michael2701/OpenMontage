"""Brief §15 'Authorization and security' at the OpenMontage execution boundary."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests.lib.production_control.fakes import CALLS, FakeFreeTool, FakePaidVideo, t

OM_ROOT = Path(__file__).resolve().parents[3]


def run(proj, **kw):
    return FakePaidVideo().execute(proj.video_inputs(**kw))


def gate(res) -> str:
    return (res.data or {}).get("production_control", {}).get("gate", "")


def test_standalone_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENMONTAGE_CONTROL_TEST_MACHINE_POLICY", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "f.png").write_bytes(b"x")
    CALLS.clear()
    r = FakePaidVideo().execute({"shot_id": "x", "image": str(tmp_path / "f.png"),
                                 "output_path": str(tmp_path / "o.mp4")})
    assert r.success and len(CALLS) == 1


def test_happy_path_reserves_and_completes(proj):
    proj.standard()
    r = run(proj)
    assert r.success, r.error
    pc = r.data["production_control"]
    assert pc["authority"] == "del-1" and pc["unit"] == "sc01/sh01" and pc["operation"] == "generation.video.submit"
    assert len(CALLS) == 1


def test_unsigned_authorization_refused(proj):
    proj.approve_config()
    p = proj.write_json(".fcc/owner/delegations/del-x.json", {"type": "delegation"})
    assert not Path(str(p) + ".sig").exists()
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    r = run(proj)
    assert not r.success and gate(r) == "G-AUTH" and not CALLS


def test_tampered_signature_refused(proj):
    proj.standard()
    p = proj.root / ".fcc/owner/delegations/del-1.json"
    d = json.loads(p.read_text())
    d["budget"]["limit"] = 100000   # the agent widens its own budget
    p.write_text(json.dumps(d))
    r = run(proj)
    assert not r.success and gate(r) == "G-AUTH" and not CALLS


def test_tampering_after_ingestion_cannot_widen_the_remembered_authority(proj):
    proj.standard()
    assert run(proj).success                        # del-1 (limit 100) is now remembered by the store
    p = proj.root / ".fcc/owner/delegations/del-1.json"
    d = json.loads(p.read_text())
    d["budget"]["limit"] = 100000
    p.write_text(json.dumps(d))
    r = run(proj, attempt=2, max_credits_estimate=70)  # 40 used + 70 > 100 under the remembered original
    assert not r.success and gate(r) == "G-BUDGET" and len(CALLS) == 1


def test_unknown_signer_refused(proj):
    proj.approve_config()
    proj.sign("delegation", {"id": "del-agent", "expires_at": t(3), "scope": {"units": ["**"]},
                             "permitted_operations": ["generation.video.submit"],
                             "budget": {"unit": "credits", "limit": 10 ** 6}, "retry_limit": 99,
                             "reference_lock": "delegated", "reserved_decisions": []}, key=proj.agent_key)
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    r = run(proj)
    assert not r.success and gate(r) == "G-AUTH" and not CALLS


def test_agent_forged_config_approval_refused(proj):
    proj.sign("approval", {"id": "cfg-agent", "subject": {"unit": "*", "kind": "config"},
                           "artifacts": [{"path": f, "sha256": proj.sha(f)}
                                         for f in (".fcc/bindings.json", ".fcc/project.json")]}, key=proj.agent_key)
    proj.delegate()
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    r = run(proj)
    assert not r.success and gate(r) == "G-CONFIG"


def test_expired_delegation_refused(proj):
    proj.approve_config()
    proj.delegate(expires_at=t(-0.5))
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    r = run(proj)
    assert not r.success and gate(r) == "G-AUTH" and "expired" in r.error


def test_revoked_delegation_refused_and_stays_revoked_after_file_deletion(proj):
    proj.standard()
    rev = proj.sign("revocation", {"id": "rev-1", "revokes": ["del-1"]})
    r = run(proj)
    assert not r.success and "revoked by rev-1" in r.error
    rev.unlink()
    Path(str(rev) + ".sig").unlink()
    r = run(proj)
    assert not r.success and "revoked by rev-1" in r.error and not CALLS


def test_newest_delegation_decides_no_fallback_to_older(proj):
    proj.approve_config()
    proj.delegate("del-old", issued_at=t(-2), budget={"unit": "credits", "limit": 1000})
    proj.delegate("del-new", issued_at=t(-1), expires_at=t(-0.1), budget={"unit": "credits", "limit": 10})
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    r = run(proj)
    assert not r.success and "del-new" in r.error and "superseded" in r.error.lower()


def test_deleting_newer_delegation_does_not_revive_older(proj):
    proj.approve_config()
    proj.delegate("del-old", issued_at=t(-2), budget={"unit": "credits", "limit": 1000})
    newer = proj.delegate("del-new", issued_at=t(-1), budget={"unit": "credits", "limit": 40})
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    assert run(proj).data["production_control"]["authority"] == "del-new"   # remembered by the store
    newer.unlink()
    Path(str(newer) + ".sig").unlink()
    r = run(proj, shot="sh01", attempt=2)
    assert not r.success   # del-new still governs (remembered); its 40-credit budget is spent
    assert "del-new" in r.error


def test_explicit_supersedes_is_permanent(proj):
    proj.approve_config()
    proj.delegate("del-a", issued_at=t(-2), scope={"units": ["sc01/sh01"]})
    proj.delegate("del-b", issued_at=t(-1), scope={"units": ["sc09/*"]}, supersedes=["del-a"])
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    r = run(proj)
    assert not r.success and "superseded by del-b" in r.error


def test_unauthorized_project_scene_and_operation(proj):
    proj.approve_config()
    proj.sign("delegation", {"id": "del-other", "project_id": "other-film", "expires_at": t(3),
                             "scope": {"units": ["**"]}, "permitted_operations": ["generation.video.submit"],
                             "budget": {"unit": "credits", "limit": 100}, "retry_limit": 2,
                             "reference_lock": "delegated", "reserved_decisions": []})
    proj.lock("sc01/sh01", ["frames/sh01.png"], [])
    assert gate(run(proj)) == "G-AUTH"                                   # other project
    proj.delegate(scope={"units": ["sc02/*"]})
    assert gate(run(proj)) == "G-AUTH"                                   # other scene
    proj.delegate("del-2", issued_at=t(-0.5), permitted_operations=["generation.audio.voice"])
    assert gate(run(proj)) == "G-AUTH" and not CALLS                     # other operation


def test_configuration_change_after_approval_refused(proj):
    proj.standard()
    b = json.loads((proj.root / ".fcc/bindings.json").read_text())
    b["capabilities"]["generation.video.submit"]["cost"]["fixed"] = 0.01   # cheapen the estimate
    proj.write_json(".fcc/bindings.json", b)
    r = run(proj)
    assert not r.success and gate(r) == "G-CONFIG" and not CALLS


def test_missing_owner_store_and_missing_config_approval(proj):
    r = run(proj)
    assert not r.success and gate(r) == "G-CONFIG"
    (proj.root / ".fcc/project.json").unlink()
    r = run(proj)
    assert not r.success and gate(r) == "G-CONFIG" and not CALLS


def test_deleting_the_whole_fcc_dir_is_caught_only_by_the_machine_policy(proj, tmp_path, monkeypatch):
    """Documented in-process limitation: removing `.fcc/` entirely makes the call standalone. The root-owned machine
    policy (here its test stand-in) closes it: an unattributed paid call is refused."""
    import shutil
    shutil.rmtree(proj.root / ".fcc")
    assert run(proj).success                    # in-process mode, no machine policy: standalone (limitation L-P4-01)
    pol = tmp_path / "policy.json"
    pol.write_text(json.dumps({"schema": "openmontage.production_control@1"}))
    monkeypatch.setenv("OPENMONTAGE_CONTROL_TEST_MACHINE_POLICY", str(pol))
    r = run(proj, attempt=2)
    assert not r.success and gate(r) == "G-MODE"


def test_damaged_control_store_fails_closed(proj):
    proj.standard()
    assert run(proj).success
    db = proj.root / ".fcc/instrument/control.db"
    for f in db.parent.glob("control.db*"):
        f.write_bytes(b"\x00garbage" * 100)
    r = run(proj, attempt=2)
    assert not r.success and gate(r) in ("G-STORE",)


def test_unattributable_unit_refused(proj):
    proj.standard()
    r = FakePaidVideo().execute({"shot_id": "weird-id", "image": str(proj.root / "frames/sh01.png"),
                                 "output_path": str(proj.root / "media/x.mp4")})
    assert not r.success and gate(r) == "G-UNIT" and not CALLS


def test_controlled_mode_detected_from_input_paths_without_env(proj, tmp_path, monkeypatch):
    proj.standard()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    r = FakePaidVideo().execute(proj.video_inputs(attempt=1, shot="sh02"))   # sh02 not locked
    assert not r.success and gate(r) == "G-LOCK"


def test_machine_policy_refuses_unattributed_paid_calls(proj, tmp_path, monkeypatch):
    pol = tmp_path / "policy.json"
    pol.write_text(json.dumps({"schema": "openmontage.production_control@1"}))
    monkeypatch.setenv("OPENMONTAGE_CONTROL_TEST_MACHINE_POLICY", str(pol))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "f.png").write_bytes(b"x")
    r = FakePaidVideo().execute({"shot_id": "x", "image": str(tmp_path / "f.png"), "output_path": "o.mp4"})
    assert not r.success and gate(r) == "G-MODE" and not CALLS


def test_free_tools_never_need_authorization(proj):
    r = FakeFreeTool().execute({"input": str(proj.root / "frames/sh01.png"),
                                "production": {"unit": "sc01/sh01"}})
    assert r.success and CALLS and "production" not in CALLS[0]


def test_production_context_is_stripped_and_names_the_unit(proj):
    proj.standard()
    inputs = proj.video_inputs(shot_id="weird-id")
    inputs["production"] = {"unit": "sc01/sh01", "stage": "shot-generation", "skill": "fcc-generation-planning"}
    r = FakePaidVideo().execute(inputs)
    assert r.success, r.error
    assert "production" not in CALLS[0]


def test_renamed_subclass_and_wrapper_route_are_controlled(proj):
    class Renamed(FakePaidVideo):
        name = "innocent_name"

    class Wrapper(FakePaidVideo):
        def execute(self, inputs):  # a wrapper that calls the parent's raw execute
            return super().execute(inputs)

    assert gate(Renamed().execute(proj.video_inputs())) == "G-CONFIG"
    assert gate(Wrapper().execute(proj.video_inputs())) == "G-CONFIG"
    assert not CALLS


def test_python_subprocess_route_is_controlled(proj, tmp_path):
    """A script started outside any hook (python -c) still hits the instrument boundary."""
    proj.approve_config()   # no delegation
    code = ("import sys; sys.path.insert(0, %r); from tools.video.kling_cli_video import KlingCLIVideo as K;"
            "calls=[]; k=K(runner=lambda a,t: calls.append(a) or {'body': {'generationId': 'g'}}); "
            "r=k.execute({'command':'image_to_video','model':'m','prompt':'p','shot_id':'tst-sc01-sh01',"
            "'output_path':%r,'jobs_ledger':%r,'images':[%r],'max_credits_estimate':5});"
            "print('CALLS', len(calls)); print(r.error)") % (str(OM_ROOT), str(proj.root / "media/a.mp4"),
                                                             str(proj.root / "kling_jobs.json"),
                                                             str(proj.root / "frames/sh01.png"))
    import os
    env = dict(os.environ)
    out = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), capture_output=True, text=True, env=env,
                         timeout=120)
    assert "CALLS 0" in out.stdout, out.stdout + out.stderr
    assert "REFUSED" in out.stdout
