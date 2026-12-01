import json
from pathlib import Path

import pytest

from lib.prod_analytics import adapter
from tests.lib import neutral_adapter as neutral_adapter_module
from tests.lib.analytics_support import signed_series

from tools.video.kling_cli_video import KlingCLIVideo


class FakeCLI:
    def __init__(self, statuses):
        self.calls = []
        self.statuses = list(statuses)

    def __call__(self, args, timeout):
        self.calls.append(args)
        if args[0] == "query_tasks":
            st = self.statuses.pop(0)
            works = [{"contentType": "video", "url": "https://x/wm.mp4",
                      "urlWithoutWatermark": "https://x/clean.mp4"}] if st == "COMPLETED" else []
            return {"ok": True, "body": {"status": st, "works": works}}
        return {"ok": True, "body": {"generationId": "gen-1", "status": "QUEUING", "creditsConsumed": 15}}




def make(tmp_path, statuses):
    cli = FakeCLI(statuses)
    got = []
    tool = KlingCLIVideo(runner=cli, downloader=lambda url, dest: (got.append(url), dest.write_bytes(b"mp4")))
    inp = {"command": "image_to_video", "model": "kling-video-v2_5", "prompt": "Anna lifts the saucepan",
           "images": [str(tmp_path / "frame.png")], "arguments": {"duration": "5", "resolution": "720p",
                                                               "enable_audio": "false"},
           "shot_id": "u01-001", "output_path": str(tmp_path / "out.mp4"),
           "jobs_ledger": str(tmp_path / "jobs.json"), "poll_seconds": 10, "analytics_check": False}
    return tool, cli, got, inp


def test_submit_poll_download_and_ledger(tmp_path):
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
    r = tool.execute(inp)
    assert r.success, r.error
    assert got == ["https://x/clean.mp4"]
    sub = cli.calls[0]
    assert sub[:3] == ["image_to_video", "--model", "kling-video-v2_5"] and "--poll=0" in sub
    assert sub[sub.index("--enable_audio") + 1] == "false"
    job = list(json.loads(Path(inp["jobs_ledger"]).read_text())["jobs"].values())[0]
    assert job["generationId"] == "gen-1" and job["creditsConsumed"] == 15 and job["state"] == "downloaded"
    assert Path(inp["output_path"] + ".json").exists()


def test_timeout_then_resume_never_resubmits(tmp_path):
    tool, cli, got, inp = make(tmp_path, ["RUNNING", "COMPLETED"])
    assert not tool.execute(inp).success
    assert tool.execute(inp).success
    submits = [c for c in cli.calls if c[0] == "image_to_video"]
    assert len(submits) == 1


def test_failed_job_is_not_resubmitted(tmp_path):
    tool, cli, got, inp = make(tmp_path, ["FAILED"])
    assert not tool.execute(inp).success
    r = tool.execute(inp)
    assert not r.success and "new attempt" in r.error
    assert len([c for c in cli.calls if c[0] == "image_to_video"]) == 1


def test_new_attempt_is_a_new_job(tmp_path):
    tool, cli, got, inp = make(tmp_path, ["FAILED", "COMPLETED"])
    tool.execute(inp)
    assert tool.execute({**inp, "attempt": 2}).success
    assert len([c for c in cli.calls if c[0] == "image_to_video"]) == 2


def test_downloaded_job_is_not_polled_again(tmp_path):
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
    assert tool.execute(inp).success
    r = tool.execute(inp)
    assert r.success and r.data["resumed"] and len(cli.calls) == 2


def test_credit_cap_blocks_submission(tmp_path):
    tool, cli, got, inp = make(tmp_path, ["COMPLETED", "COMPLETED"])
    capped = {**inp, "credit_cap": 20, "credits_per_second": 3}
    assert tool.execute(capped).success                     # 0 + 15 <= 20
    r = tool.execute({**capped, "attempt": 2})              # 15 + 15 > 20
    assert not r.success and "credit cap" in r.error
    assert len([c for c in cli.calls if c[0] == "image_to_video"]) == 1


def test_poll_response_shape(tmp_path):
    class PollCLI(FakeCLI):
        def __call__(self, args, timeout):
            if args[0] == "query_tasks":
                self.calls.append(args)
                return {"ok": True, "body": {"polled": True, "timedOut": False, "generations": [
                    {"generationId": "gen-1", "status": "COMPLETED", "result": {"status": "COMPLETED", "works": [
                        {"contentType": "video", "url": "https://x/wm.mp4", "urlWithoutWatermark": "https://x/clean.mp4"}]}}]}}
            return super().__call__(args, timeout)
    cli = PollCLI([])
    got = []
    tool = KlingCLIVideo(runner=cli, downloader=lambda u, d: (got.append(u), d.write_bytes(b"x")))
    _, _, _, inp = make(tmp_path, [])
    assert tool.execute(inp).success and got == ["https://x/clean.mp4"]


def test_ledger_save_merges_concurrent_writers(tmp_path):
    """Two submitters holding stale copies must not drop each other's jobs."""
    from tools.video.kling_cli_video import KlingCLIVideo
    p = tmp_path / "jobs.json"
    a = KlingCLIVideo._load(p)  # both processes load the empty ledger
    b = KlingCLIVideo._load(p)
    a["jobs"]["A"] = {"state": "submitted", "creditsConsumed": 50}
    KlingCLIVideo._save(p, a)
    b["jobs"]["B"] = {"state": "downloaded", "creditsConsumed": 15}
    KlingCLIVideo._save(p, b)  # stale copy without A
    a["jobs"]["A"]["state"] = "downloaded"
    KlingCLIVideo._save(p, a)  # stale copy without B
    jobs = KlingCLIVideo._load(p)["jobs"]
    assert set(jobs) == {"A", "B"} and jobs["A"]["state"] == "downloaded"


@pytest.fixture()
def neutral_adapter():
    adapter.use(neutral_adapter_module)
    yield
    adapter.use(None)


def test_project_pre_submit_findings_refuse_only_when_high(tmp_path, neutral_adapter):
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
    inp.pop("analytics_check")
    inp["analytics_check"] = True
    inp["credits_per_second"] = 3
    r = tool.execute(dict(inp, prompt="a FORBIDDEN thing"))
    assert not r.success and "T-WORD" in r.error and "not submitted" in r.error and cli.calls == []
    r = tool.execute(dict(inp, prompt="an ODD thing"))              # MEDIUM: allowed; budget is checked next
    assert "T-ODD" not in (r.error or "")


def test_no_adapter_means_no_project_checks(tmp_path):
    adapter.use(None)
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
    inp["prompt"] = "a FORBIDDEN thing"                              # analytics_check False in make(); same with True
    assert tool.execute(inp).success


def test_a_failing_adapter_refuses_the_submit(tmp_path):
    class Broken:
        @staticmethod
        def pre_submit(tool, inputs):
            raise RuntimeError("boom")
    adapter.use(Broken)
    try:
        tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
        inp["analytics_check"] = True
        r = tool.execute(inp)
        assert not r.success and "boom" in r.error and cli.calls == []
    finally:
        adapter.use(None)


def _plain_series(tmp_path, monkeypatch):
    from lib.prod_analytics import series_root
    d = tmp_path / "plain"
    d.mkdir()
    monkeypatch.setattr(series_root, "CONFIG", series_root.SeriesConfig(series_dir=d, title="P", code="p"))
    monkeypatch.setattr(series_root, "CONFIG_ERROR", None)
    monkeypatch.setenv("OM_ANALYTICS_DB", str(tmp_path / "analytics" / "production.db"))


def test_a_standalone_paid_call_in_a_controlled_series_is_refused(tmp_path, monkeypatch, neutral_adapter):
    """Its spend would only be visible in the control store, which a standalone call never writes: refuse."""
    signed_series(tmp_path, monkeypatch)
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
    inp.pop("analytics_check")
    inp["credits_per_second"] = 3
    r = tool.execute(inp)
    assert not r.success and "controlled project" in r.error and cli.calls == []


def test_without_a_signed_delegation_nothing_is_allowed(tmp_path, monkeypatch, neutral_adapter):
    _plain_series(tmp_path, monkeypatch)
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
    inp.pop("analytics_check")
    inp["credits_per_second"] = 3
    r = tool.execute(inp)
    assert not r.success and "no signed delegation" in r.error and cli.calls == []
    r = tool.execute(dict(inp, shot_id="not-attributable"))          # a shot id the adapter cannot attribute: not checked here
    assert "no signed delegation" not in (r.error or "")


def test_unverified_price_needs_the_declared_upper_bound(tmp_path, monkeypatch, neutral_adapter):
    _plain_series(tmp_path, monkeypatch)
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
    inp.pop("analytics_check")
    inp.update(shot_id="u01-cal-E2a", model="kling-video-v4_0")
    r = tool.execute(inp)
    assert not r.success and "max_credits_estimate" in r.error and cli.calls == []


def test_a_series_in_error_refuses_the_submit(tmp_path, monkeypatch):
    from lib.prod_analytics import series_root
    adapter.use(None)
    monkeypatch.setattr(series_root, "CONFIG_ERROR", series_root.SeriesConfigError("two active series"))
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"])
    inp["analytics_check"] = True
    r = tool.execute(inp)
    assert not r.success and "two active series" in r.error and cli.calls == []


def test_image_job_saves_every_image(tmp_path):
    class ImgCLI(FakeCLI):
        def __call__(self, args, timeout):
            self.calls.append(args)
            if args[0] == "query_tasks":
                return {"ok": True, "body": {"status": "COMPLETED", "works": [
                    {"contentType": "image", "url": "https://x/1.png"}, {"contentType": "image", "url": "https://x/2.png"}]}}
            return {"ok": True, "body": {"generationId": "img-1", "creditsConsumed": 8}}
    cli = ImgCLI([])
    got = []
    tool = KlingCLIVideo(runner=cli, downloader=lambda url, dest: (got.append(url), dest.write_bytes(b"png")))
    inp = {"command": "image_to_image", "model": "kling-image-v3_0_omni", "prompt": "same kitchen, reverse angle",
           "inputs": {"image_1": str(tmp_path / "master.png")}, "arguments": {"imageCount": 2},
           "shot_id": "u01-cal-E1", "output_path": str(tmp_path / "rev.png"),
           "jobs_ledger": str(tmp_path / "jobs.json"), "analytics_check": False}
    r = tool.execute(inp)
    assert r.success, r.error
    job = r.data["job"]
    assert job["files"] == [str(tmp_path / "rev_1.png"), str(tmp_path / "rev_2.png")] and got == ["https://x/1.png", "https://x/2.png"]


POLICY = {"max_attempts": 3, "failure_codes": ["prompt", "start_frame", "stochastic", "grade"],
          "variables": ["prompt", "start_frame", "references", "model", "arguments"], "no_retry_codes": ["grade"]}


def test_controlled_regeneration_under_a_retry_policy(tmp_path):
    """a retry names the failure, keeps the observation apart from the hypothesis and
    declares what changed; the tool checks it against the real difference; beyond max_attempts the owner decides."""
    (tmp_path / "frame.png").write_bytes(b"f1")
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"] * 5)
    inp = {**inp, "retry_policy": POLICY, "prompt_version": "v1"}
    assert tool.execute(inp).success                                   # attempt 1: no retry record needed
    a2 = {**inp, "attempt": 2, "output_path": str(tmp_path / "o2.mp4")}
    r = tool.execute(a2)
    assert not r.success and "failure code" in r.error
    r = tool.execute({**a2, "retry": {"failure_code": "grade", "observed": "too warm"}})
    assert not r.success and "grade" in r.error
    r = tool.execute({**a2, "retry": {"failure_code": "prompt", "observed": "she lifts the pot twice"}})
    assert not r.success and "nothing differs" in r.error
    a2p = {**a2, "prompt": "Anna lifts the saucepan once", "prompt_version": "v2"}
    r = tool.execute({**a2p, "retry": {"failure_code": "prompt", "observed": "twice", "changed": ["start_frame"]}})
    assert not r.success and "real changes ['prompt']" in r.error
    r = tool.execute({**a2p, "retry": {"failure_code": "prompt", "observed": "she lifts the pot twice",
                                       "hypothesis": "two verbs read as two actions", "changed": ["prompt"]}})
    assert r.success, r.error
    job = next(j for j in json.loads(Path(inp["jobs_ledger"]).read_text())["jobs"].values() if j["attempt"] == 2)
    assert job["changes"] == {"changed": ["prompt"], "one_variable": True} and job["prompt_version"] == "v2"
    assert job["retry"]["hypothesis"] == "two verbs read as two actions" and job["fingerprint"]["prompt"]
    a3 = {**a2p, "attempt": 3, "output_path": str(tmp_path / "o3.mp4")}
    (tmp_path / "frame.png").write_bytes(b"f2")                        # the same file name, new pixels: a change
    r = tool.execute({**a3, "retry": {"failure_code": "stochastic", "observed": "a hand morphs"}})
    assert not r.success and "retried unchanged" in r.error
    (tmp_path / "frame.png").write_bytes(b"f1")
    assert tool.execute({**a3, "retry": {"failure_code": "stochastic", "observed": "a hand morphs"}}).success
    a4 = {**a3, "attempt": 4, "output_path": str(tmp_path / "o4.mp4")}
    r = tool.execute({**a4, "retry": {"failure_code": "stochastic", "observed": "a hand morphs again"}})
    assert not r.success and "the owner decides" in r.error
    assert tool.execute({**a4, "retry": {"failure_code": "stochastic", "observed": "again",
                                         "owner_decision": "retry approved"}}).success


def test_a_retry_whose_input_file_is_missing_is_not_trusted(tmp_path):
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"] * 2)
    (tmp_path / "frame.png").write_bytes(b"f1")
    inp = {**inp, "retry_policy": POLICY}
    assert tool.execute(inp).success
    (tmp_path / "frame.png").unlink()
    r = tool.execute({**inp, "attempt": 2, "output_path": str(tmp_path / "o2.mp4"),
                      "retry": {"failure_code": "stochastic", "observed": "a hand morphs"}})
    assert not r.success and "input file not found" in r.error


def test_poll_of_one_job_never_reverts_another_jobs_update(tmp_path):
    """E finding 12 (p02): job X loads the ledger, polls ~15 min; meanwhile job Y downloads and saves. X's save after
    its poll must not write back its stale copy of Y ("submitted" while Y's sidecar says downloaded)."""
    ledger = tmp_path / "jobs.json"

    class Interleaved(FakeCLI):
        """While X polls, a second tool run completes Y in the same ledger (another process)."""
        def __call__(self, args, timeout):
            self.calls.append(args)
            if args[0] == "query_tasks" and args[1] == "gen-X":
                y_tool, _, _, y_inp = make(tmp_path, ["COMPLETED"])   # same job as Y: resumes polling, no submit
                assert y_tool.execute(y_inp).success           # Y: submitted earlier, downloaded now
                return {"ok": True, "body": {"status": "COMPLETED", "works": [
                    {"contentType": "video", "url": "https://x/x.mp4"}]}}
            return {"ok": True, "body": {"generationId": "gen-X", "creditsConsumed": 15}}

    tool, cli, got, inp = make(tmp_path, ["RUNNING"])
    y_inp = {**inp}                                            # Y = the default job of make(): submit it, leave it pending
    assert not tool.execute(y_inp).success
    y_key = KlingCLIVideo.job_key(y_inp)
    assert json.loads(ledger.read_text())["jobs"][y_key]["state"] == "pending"
    x = KlingCLIVideo(runner=Interleaved([]), downloader=lambda u, d: d.write_bytes(b"x"))
    x_inp = {**inp, "shot_id": "u01-002", "output_path": str(tmp_path / "x.mp4")}
    assert x.execute(x_inp).success
    jobs = json.loads(ledger.read_text())["jobs"]
    assert jobs[y_key]["state"] == "downloaded", "X's stale copy of Y overwrote Y's download"
    assert jobs[KlingCLIVideo.job_key(x_inp)]["state"] == "downloaded"


def test_credits_charged_provider_then_query_tasks_then_price_table(tmp_path):
    """T19: Kling omits creditsConsumed for most frame jobs. A completed job is settled at the provider's number
    (submit or query_tasks), else at the verified price table (basis 'price-table'), never at the 32 estimate."""
    def run(submit_credits, polled_credits, **over):
        class C(FakeCLI):
            def __call__(self, args, timeout):
                self.calls.append(args)
                if args[0] == "query_tasks":
                    body = {"status": "COMPLETED", "works": [{"contentType": "image", "url": "https://x/1.png"}]}
                    if polled_credits is not None:
                        body["creditsConsumed"] = polled_credits
                    return {"ok": True, "body": body}
                body = {"generationId": "img-1"}
                if submit_credits is not None:
                    body["creditsConsumed"] = submit_credits
                return {"ok": True, "body": body}
        sub = tmp_path / str(len(list(tmp_path.iterdir())))
        sub.mkdir()
        tool = KlingCLIVideo(runner=C([]), downloader=lambda u, d: d.write_bytes(b"png"))
        inp = {"command": "image_to_image", "model": "kling-image-v3_0_omni", "prompt": "p",
               "inputs": {"image_1": str(sub / "m.png")}, "max_credits_estimate": 32,
               "arguments": {"img_resolution": "2k", "aspect_ratio": "16:9", "imageCount": "4"},
               "shot_id": "u01-p02-x", "output_path": str(sub / "f.png"), "jobs_ledger": str(sub / "j.json"),
               "analytics_check": False, **over}
        r = tool.execute(inp)
        assert r.success, r.error
        return r, tool
    r, tool = run(8, None)
    assert (r.data["credits_charged"], r.data["credits_basis"]) == (8, "provider")
    r, tool = run(None, 8)
    assert (r.data["credits_charged"], r.data["credits_basis"]) == (8, "provider")
    assert r.data["job"]["creditsConsumed"] == 8 and r.data["job"]["credits_source"] == "query_tasks"
    r, tool = run(None, None)
    assert (r.data["credits_charged"], r.data["credits_basis"]) == (8.0, "price-table")
    assert r.data["job"]["creditsConsumed"] is None                       # the provider's field is never invented
    assert r.data["job"]["estimate"] == 32 and tool.control_actual_charge(r, "kling_credits") == 8.0
    assert tool.control_actual_basis(r, "kling_credits") == "price-table"
    r, tool = run(None, None, model="kling-unpriced-model")
    assert r.data["credits_charged"] is None and tool.control_actual_charge(r, "kling_credits") is None


def test_price_table_states_the_verified_kling_image_price():
    """223 provider-reported kling-image-v3_0_omni 2k jobs of 4 images cost 8 each, not the 32 once assumed."""
    four = {"model": "kling-image-v3_0_omni", "arguments": {"img_resolution": "2k", "imageCount": "4"}}
    assert KlingCLIVideo.price_table_charge(four)[0] == 8
    assert KlingCLIVideo.price_table_charge({**four, "arguments": {"img_resolution": "2k", "imageCount": 2}})[0] == 4
    assert KlingCLIVideo.price_table_charge({"model": "kling-video-v2_5", "arguments": {
        "duration": 5, "resolution": "720p", "enable_audio": "false"}})[0] == 15
    assert KlingCLIVideo.price_table_charge({"model": "kling-video-v2_5", "arguments": {
        "duration": 5, "resolution": "720p", "enable_audio": "true"}}) is None   # no verified price: no guess


def test_standalone_retry_cap_still_needs_the_owner_words(tmp_path):
    """Standalone (not controlled): beyond max_attempts the local cap holds unless retry.owner_decision is given."""
    (tmp_path / "frame.png").write_bytes(b"f1")
    tool, cli, got, inp = make(tmp_path, ["COMPLETED"] * 3)
    inp = {**inp, "retry_policy": {**POLICY, "max_attempts": 1}}
    assert tool.execute(inp).success
    a2 = {**inp, "attempt": 2, "output_path": str(tmp_path / "o2.mp4"),
          "retry": {"failure_code": "stochastic", "observed": "a hand morphs"}}
    r = tool.execute(a2)
    assert not r.success and "the owner decides" in r.error
    assert tool.execute({**a2, "retry": {**a2["retry"], "owner_decision": "retry approved"}}).success
