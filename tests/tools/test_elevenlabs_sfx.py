from types import SimpleNamespace

from tools.audio.elevenlabs_sfx import ElevenLabsSFX


def test_sfx_posts_sound_generation_and_writes_mp3(tmp_path, monkeypatch):
    sent = {}

    def post(url, headers, json, timeout):
        sent.update(url=url, body=json)
        return SimpleNamespace(status_code=200, content=b"ID3mp3", headers={"character-cost": "14"}, text="")

    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setattr("tools.audio.elevenlabs_sfx.requests.post", post)
    out = tmp_path / "door_v1.mp3"
    r = ElevenLabsSFX().execute({"text": "door creaks", "duration_seconds": 1.5, "prompt_influence": 0.6,
                                 "model_id": "eleven_text_to_sound_v2", "output_path": str(out)})
    assert r.success, r.error
    assert sent["url"].endswith("/v1/sound-generation") and sent["body"]["duration_seconds"] == 1.5
    assert out.read_bytes() == b"ID3mp3"
    assert ElevenLabsSFX().control_actual_charge(r, "elevenlabs_chars") == 14.0


def test_validation_failure_is_not_submitted(tmp_path, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    r = ElevenLabsSFX().execute({"text": "", "output_path": str(tmp_path / "x.mp3")})
    assert not r.success and r.data["provider_submitted"] is False
