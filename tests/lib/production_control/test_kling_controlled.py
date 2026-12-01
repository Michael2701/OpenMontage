"""OM-2 / OM-4 on the real Kling tool (provider CLI faked): fail closed in controlled projects; the signed delegation
budget replaces seed.py; resume after a poll timeout never resubmits and never double-charges."""
from __future__ import annotations

import json
from pathlib import Path

from lib.production_control.store import Store
from tools.video.kling_cli_video import KlingCLIVideo

POLICY = {"max_attempts": 3, "failure_codes": ["stochastic", "geometry"], "variables": ["prompt", "start_frame"],
          "no_retry_codes": []}


class FakeCLI:
    def __init__(self, statuses, credits=30):
        self.calls, self.statuses, self.credits = [], list(statuses), credits

    def __call__(self, args, timeout):
        self.calls.append(args)
        if args[0] == "query_tasks":
            st = self.statuses.pop(0)
            works = [{"contentType": "video", "url": "https://x/c.mp4"}] if st == "COMPLETED" else []
            return {"ok": True, "body": {"status": st, "works": works}}
        return {"ok": True, "body": {"generationId": "gen-1", "status": "QUEUING", "creditsConsumed": self.credits}}


def kling(proj, statuses, **kw):
    cli = FakeCLI(statuses)
    tool = KlingCLIVideo(runner=cli, downloader=lambda url, dest: (dest.parent.mkdir(parents=True, exist_ok=True), dest.write_bytes(b"mp4")))
    inp = {"command": "image_to_video", "model": "kling-v2-5-turbo", "prompt": "a", "shot_id": "tst-sc01-sh01",
           "images": [str(proj.root / "frames/sh01.png")], "arguments": {"duration": "5"},
           "output_path": str(proj.root / "media/sh01_a1.mp4"), "jobs_ledger": str(proj.root / "kling_jobs.json"),
           "poll_seconds": 1, "max_credits_estimate": 35, "retry_policy": POLICY}
    inp.update(kw)
    return tool, cli, inp


def rows(proj):
    st = Store(proj.root / ".fcc/instrument/control.db")
    try:
        return [dict(r) for r in st.reservations("test-film")]
    finally:
        st.close()


def submits(cli):
    return [c for c in cli.calls if c[0] != "query_tasks"]


def test_controlled_kling_success_charges_actual_credits(proj):
    proj.standard()
    tool, cli, inp = kling(proj, ["COMPLETED"])
    r = tool.execute(inp)
    assert r.success, r.error
    row = rows(proj)[0]
    assert row["state"] == "completed" and row["actual"] == 30 and row["consumed"] == 30
    assert row["estimate"] == 40       # binding floor 40 > caller's 35


def test_analytics_check_false_is_refused_in_a_controlled_project(proj):
    proj.standard()
    tool, cli, inp = kling(proj, ["COMPLETED"], analytics_check=False)
    r = tool.execute(inp)
    assert not r.success and "analytics_check=false" in r.error and not submits(cli)
    assert rows(proj)[0]["state"] == "released"     # pre-submission refusal frees the reservation


def test_missing_retry_policy_is_refused_in_a_controlled_project(proj):
    proj.standard()
    tool, cli, inp = kling(proj, ["COMPLETED"])
    inp.pop("retry_policy")
    r = tool.execute(inp)
    assert not r.success and "retry_policy" in r.error and not submits(cli)


def test_standalone_kling_keeps_documented_behaviour(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "f.png").write_bytes(b"x")
    cli = FakeCLI(["COMPLETED"])
    tool = KlingCLIVideo(runner=cli, downloader=lambda u, d: d.write_bytes(b"mp4"))
    r = tool.execute({"command": "image_to_video", "model": "m", "prompt": "p", "shot_id": "demo-1",
                      "images": [str(tmp_path / "f.png")], "output_path": str(tmp_path / "o.mp4"),
                      "jobs_ledger": str(tmp_path / "j.json"), "poll_seconds": 1, "analytics_check": False})
    assert r.success


def test_signed_budget_replaces_seed_budgets_for_new_segments(proj):
    """A shot of a new part has no other budget source; the signed delegation is the budget (OM-4)."""
    proj.bindings["instrument"]["unit_rules"].append(
        {"input": "shot_id", "pattern": r"u01-(p\d\d)-(.+)", "unit": "u01_{1}/{2}"})
    proj.write_json(".fcc/bindings.json", proj.bindings)
    proj.approve_config()
    proj.delegate(scope={"units": ["u01_p02/*"]})
    proj.lock("u01_p02/006.1A", ["frames/sh01.png"], [])
    tool, cli, inp = kling(proj, ["COMPLETED"], shot_id="u01-p02-006.1A")
    r = tool.execute(inp)
    assert r.success, r.error
    assert rows(proj)[0]["unit"] == "u01_p02/006.1A"


def test_poll_timeout_then_resume_does_not_resubmit_or_double_charge(proj):
    proj.standard()
    tool, cli, inp = kling(proj, ["RUNNING", "COMPLETED"])
    r1 = tool.execute(inp)
    assert not r1.success                               # pending after the poll timeout
    assert rows(proj)[0]["state"] == "failed"           # charged its estimate meanwhile
    r2 = tool.execute(inp)                              # provider evidence: generationId in the jobs ledger
    assert r2.success, r2.error
    assert len(submits(cli)) == 1
    rs = rows(proj)
    assert len(rs) == 1 and rs[0]["consumed"] == 30     # settled to the actual cost once


def test_unknown_submission_without_provider_evidence_is_never_resubmitted(proj):
    proj.standard()
    tool, cli, inp = kling(proj, ["COMPLETED"])

    def crash(args, timeout):
        raise ConnectionError("lost the reply after sending")
    tool._run = crash
    try:
        tool.execute(inp)
    except ConnectionError:
        pass
    assert rows(proj)[0]["state"] == "unknown"
    tool2, cli2, _ = kling(proj, ["COMPLETED"])
    r = tool2.execute(inp)
    assert not r.success and "never retried automatically" in r.error and not submits(cli2)


def test_image_commands_map_to_the_image_operation(proj):
    proj.standard()
    tool, cli, inp = kling(proj, ["COMPLETED"], command="text_to_image", images=[], max_credits_estimate=4)
    inp.pop("retry_policy")
    r = tool.execute(inp)
    assert rows(proj)[0]["operation"] == "generation.image.submit"
    assert rows(proj)[0]["estimate"] == 8


class CountingCLI(FakeCLI):
    """A new generationId per submit; the submit response may omit creditsConsumed (as Kling does for most frames)."""
    def __init__(self, statuses, credits=30, kind="video"):
        super().__init__(statuses, credits)
        self.kind, self.n = kind, 0

    def __call__(self, args, timeout):
        if args[0] == "query_tasks":
            self.calls.append(args)
            st = self.statuses.pop(0)
            return {"ok": True, "body": {"status": st, "works": [{"contentType": self.kind, "url": "https://x/c"}]}}
        self.calls.append(args)
        self.n += 1
        body = {"generationId": f"gen-{self.n}", "status": "QUEUING"}
        if self.credits is not None:
            body["creditsConsumed"] = self.credits
        return {"ok": True, "body": body}


def test_controlled_retry_cap_is_the_signed_delegation_not_agent_written_owner_words(proj):
    """D §2 C1/C6: in a controlled project the tool's local max_attempts and its retry.owner_decision escape (text the
    agent writes) do not apply; the signed delegation's retry_limit (G-RETRY) is the only limit."""
    proj.approve_config()
    proj.delegate(budget={"unit": "credits", "limit": 1000}, retry_limit=3)
    proj.lock("sc01/sh01", ["frames/sh01.png", "specs/sh01.gen.json"], identities=[])
    tool, _, inp = kling(proj, [], retry_policy={**POLICY, "max_attempts": 1})
    tool._run = cli = CountingCLI(["COMPLETED"] * 4)
    assert tool.execute(inp).success
    retry = {"failure_code": "stochastic", "observed": "a hand morphs"}
    for n in (2, 3):     # beyond the local max_attempts 1, no owner words: allowed, the delegation permits 3
        r = tool.execute({**inp, "attempt": n, "output_path": str(proj.root / f"media/sh01_a{n}.mp4"), "retry": retry})
        assert r.success, r.error
    r = tool.execute({**inp, "attempt": 4, "output_path": str(proj.root / "media/sh01_a4.mp4"),
                      "retry": {**retry, "owner_decision": "retry approved"}})
    assert not r.success and "attempt limit reached" in r.error      # G-RETRY; the "owner words" change nothing
    assert len(submits(cli)) == 3


def test_controlled_frame_without_provider_credits_settles_at_the_price_table(proj):
    """T19: the submit and query responses carry no creditsConsumed; the reservation (estimate 32) settles at the
    verified price (8 for a 4-image kling-image-v3_0_omni 2k job), with the basis recorded."""
    proj.bindings["capabilities"]["generation.image.submit"]["cost"] = {"resource": "credits", "fixed": 32}
    proj.write_json(".fcc/bindings.json", proj.bindings)
    proj.approve_config()
    proj.delegate(budget={"unit": "credits", "limit": 1000})
    tool, _, inp = kling(proj, [], command="image_to_image", model="kling-image-v3_0_omni", images=None,
                         inputs={"image_1": str(proj.root / "frames/sh01.png")}, max_credits_estimate=32,
                         arguments={"img_resolution": "2k", "aspect_ratio": "16:9", "imageCount": "4"},
                         output_path=str(proj.root / "frames/sh01_k.png"))
    inp.pop("images")
    tool._run = CountingCLI(["COMPLETED"], credits=None, kind="image")
    r = tool.execute(inp)
    assert r.success, r.error
    row = rows(proj)[0]
    assert row["estimate"] == 32 and row["state"] == "completed" and row["actual"] == 8 and row["consumed"] == 8
    assert json.loads(row["detail"])["actual_basis"] == "price-table"
