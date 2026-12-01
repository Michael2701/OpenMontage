import base64
import json
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

from tools.analysis.typesafe_jev import IMAGE_HEADER, MAX_TEXT_BYTES, USD_PER_INPUT_TOKEN, TypeSafeJev

QUESTIONS = {"ok": {"type": "noul", "instructions": "Is the frame img1 usable?"},
             "size": {"type": "choice", "instructions": "Shot size of img1?", "criteria": {"wide": None, "close": None}}}
OK_ONLY = {"ok": QUESTIONS["ok"]}


def _reply(answers=None, tokens=500, status=200):
    body = {"model": "jev-1.14.0", "answers": answers if answers is not None else
            {"ok": {"type": "noul", "noul": 0.9},
             "size": {"type": "choice", "choice": "wide", "confidence": 0.8, "probabilities": {"wide": 0.8}}},
            "usage": {"input_tokens": tokens, "output_tokens": 3}}
    return SimpleNamespace(status_code=status, json=lambda: body, text=json.dumps(body))


def _ok_reply(tokens=500):
    return _reply(answers={"ok": {"type": "noul", "noul": 0.2}}, tokens=tokens)


@pytest.fixture
def post(monkeypatch, tmp_path):
    sent = {}

    def fake(url, headers, data, timeout):
        sent.update(url=url, headers=headers, body=json.loads(data), timeout=timeout, calls=sent.get("calls", 0) + 1)
        r = sent.get("reply") or _reply()
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k-test")
    monkeypatch.setattr("tools.analysis.typesafe_jev.requests.post", fake)
    return sent


def _png(path, w=640, h=360):
    Image.new("RGB", (w, h), (10, 20, 30)).save(path)
    return path


def _run(**kw):
    return TypeSafeJev().execute({"state": "s", "questions": OK_ONLY, "output_path": "res/a.json", **kw})


def test_posts_questions_and_images_and_charges_input_tokens(tmp_path, post):
    img = _png(tmp_path / "f.png")
    r = TypeSafeJev().execute({"state": {"frame": "img1"}, "questions": QUESTIONS,
                               "images": [{"key": "img1", "path": "f.png"}], "output_path": "res/a.json",
                               "timeout_seconds": 30})
    assert r.success, r.error
    assert post["url"] == "https://api.typesafe.ai/v1/systemone" and post["timeout"] == 30
    assert post["headers"]["Authorization"] == "Bearer k-test" and post["headers"][IMAGE_HEADER] == "true"
    assert post["body"]["model"] == "jev-latest"
    asset = post["body"]["assets"]["img1"]
    assert asset["format"] == "png" and base64.b64decode(asset["data_base64"]) == img.read_bytes()
    assert r.cost_usd == pytest.approx(500 * USD_PER_INPUT_TOKEN)
    assert TypeSafeJev().control_actual_charge(r, "usd") == pytest.approx(500 * USD_PER_INPUT_TOKEN)
    out = tmp_path / "res" / "a.json"
    saved = json.loads(out.read_text())
    assert saved["answers"]["size"]["choice"] == "wide" and "k-test" not in out.read_text()
    assert not (tmp_path / "res" / "a.json.part").exists()


def test_text_only_request_has_no_image_header(post):
    post["reply"] = _ok_reply()
    r = _run(state="a ticket")
    assert r.success, r.error
    assert IMAGE_HEADER not in post["headers"] and "assets" not in post["body"]


def test_missing_usage_is_unreported_and_charges_the_reservation(post):
    post["reply"] = SimpleNamespace(status_code=200, text="", json=lambda: {"answers": {"ok": {"noul": 0.5}}})
    r = _run()
    assert r.success and r.data["cost_status"] == "unreported"
    assert TypeSafeJev().control_actual_charge(r, "usd") is None


@pytest.mark.parametrize("tokens", [-1, True, "12", None])
def test_bad_token_counts_are_not_charged_as_numbers(post, tokens):
    post["reply"] = _reply(answers={"ok": {"noul": 0.5}}, tokens=tokens)
    assert _run().cost_usd is None


def test_reply_missing_an_answer_is_a_failure_not_a_no_and_charges_the_tokens(post):
    post["reply"] = _reply(answers={"ok": {"type": "noul", "noul": 0.1}}, tokens=900)
    r = TypeSafeJev().execute({"state": "img1", "questions": QUESTIONS, "output_path": "a.json"})
    assert not r.success and "exactly the questions" in r.error
    assert r.data.get("provider_submitted") is not False          # processed: production control must not release
    assert TypeSafeJev().control_actual_charge(r, "usd") == pytest.approx(900 * USD_PER_INPUT_TOKEN)


@pytest.mark.parametrize("status,released", [(400, True), (401, True), (413, True), (415, True), (422, True),
                                             (429, False), (500, False), (529, False)])
def test_provider_errors_release_only_documented_refusals_and_never_echo_the_key(post, status, released):
    post["reply"] = SimpleNamespace(status_code=status, text='{"error":"nope"}', json=lambda: {})
    r = _run()
    assert not r.success and str(status) in r.error and "k-test" not in r.error
    assert (r.data.get("provider_submitted") is False) is released


def test_timeout_is_maybe_submitted(post):
    post["reply"] = requests.Timeout("read timed out")
    r = _run()
    assert not r.success and r.data.get("provider_submitted") is not False


def test_non_json_200_reply_is_a_failure(post):
    def bad():
        raise ValueError("no json")
    post["reply"] = SimpleNamespace(status_code=200, text="<html>", json=bad)
    r = _run()
    assert not r.success and "not JSON" in r.error and r.data.get("provider_submitted") is not False


@pytest.mark.parametrize("size", [(200, 400), (2000, 1000), (1568, 1568 + 1)])
def test_out_of_range_image_is_refused_before_sending(tmp_path, post, size):
    _png(tmp_path / "big.png", *size)
    r = _run(state="img1", images=[{"key": "img1", "path": "big.png"}])
    assert not r.success and r.data["provider_submitted"] is False and "url" not in post


def test_truncated_image_is_refused_before_sending(tmp_path, post):
    data = _png(tmp_path / "f.png").read_bytes()
    (tmp_path / "f.png").write_bytes(data[: len(data) // 2])
    r = _run(state="img1", images=[{"key": "img1", "path": "f.png"}])
    assert not r.success and r.data["provider_submitted"] is False and "url" not in post


def test_rotated_jpeg_is_refused_before_sending(tmp_path, post):
    im = Image.new("RGB", (640, 360))
    exif = im.getexif()
    exif[0x0112] = 6
    im.save(tmp_path / "r.jpg", exif=exif)
    r = _run(state="img1", images=[{"key": "img1", "path": "r.jpg"}])
    assert not r.success and "orientation" in r.error and "url" not in post


def test_unreferenced_image_and_box_without_image_are_refused(tmp_path, post):
    _png(tmp_path / "f.png")
    r = _run(state="no reference here", questions={"ok": {"type": "noul", "instructions": "usable?"}},
             images=[{"key": "img1", "path": "f.png"}])
    assert not r.success and "not referenced" in r.error and r.data["provider_submitted"] is False
    r = _run(questions={"where": {"type": "box", "instructions": "the cup"}})
    assert not r.success and "box question needs" in r.error and "url" not in post


def test_oversized_text_and_output_outside_the_working_directory_are_refused(post):
    r = _run(state="x" * (MAX_TEXT_BYTES + 1))
    assert not r.success and r.data["provider_submitted"] is False and len(r.error) < 700
    r = _run(output_path="../elsewhere.json")
    assert not r.success and "outside the working directory" in r.error and "url" not in post


def test_missing_key_is_not_submitted(post, monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    r = _run()
    assert not r.success and r.data["provider_submitted"] is False and "url" not in post


def test_estimate_is_positive_and_grows_with_images(tmp_path, post):
    _png(tmp_path / "f.png", 1568, 1568)
    text = TypeSafeJev().estimate_cost({"state": "img1", "questions": OK_ONLY, "output_path": "a.json"})
    with_img = TypeSafeJev().estimate_cost({"state": "img1", "questions": OK_ONLY, "output_path": "a.json",
                                            "images": [{"key": "img1", "path": "f.png"}]})
    assert 0 < text < with_img < 0.001


def test_unknown_question_type_and_extra_fields_are_refused(post):
    r = _run(questions={"q": {"type": "essay"}})
    assert not r.success and r.data["provider_submitted"] is False
    r = _run(api_key="x")
    assert not r.success and r.data["provider_submitted"] is False and "url" not in post


def test_classified_as_paid_analysis_external():
    from lib.production_control.guard import DEFAULT_OPERATIONS, billing_class
    t = TypeSafeJev()
    assert billing_class(t) == "paid" and DEFAULT_OPERATIONS[t.capability] == "analysis.external"
