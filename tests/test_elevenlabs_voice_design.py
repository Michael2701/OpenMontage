import base64
import json
from types import SimpleNamespace

from tools.audio.elevenlabs_voice_design import ElevenLabsVoiceDesign

TEXT = "The tram was late again this morning, so I walked the whole way. " * 2
DESC = "A calm man in his late thirties, quiet mid baritone, neutral English accent."


class FakeTTV:
    def __init__(self):
        self.calls = []

    def design(self, **kw):
        self.calls.append(("design", kw))
        audio = base64.b64encode(b"ID3fake").decode()
        return SimpleNamespace(previews=[
            SimpleNamespace(audio_base_64=audio, generated_voice_id=f"gen{i}", duration_secs=4.0,
                            language="en") for i in range(3)], text=kw["text"])

    def create(self, **kw):
        self.calls.append(("create", kw))
        return SimpleNamespace(voice_id="voice123")


def tool():
    fake = FakeTTV()
    return ElevenLabsVoiceDesign(client=SimpleNamespace(text_to_voice=fake)), fake


def test_design_writes_previews_and_sidecar(tmp_path):
    t, fake = tool()
    r = t.execute({"mode": "design", "voice_description": DESC, "text": TEXT, "name": "ben_a",
                   "output_dir": str(tmp_path), "seed": 7})
    assert r.success, r.error
    assert [p["generated_voice_id"] for p in r.data["previews"]] == ["gen0", "gen1", "gen2"]
    assert (tmp_path / "ben_a_p1.mp3").read_bytes() == b"ID3fake"
    side = json.loads((tmp_path / "ben_a_design.json").read_text())
    assert side["request"]["seed"] == 7 and side["request"]["model_id"] == "eleven_ttv_v3"
    assert side["billing"]["cost_usd"] is None and r.cost_usd is None


def test_design_never_overwrites(tmp_path):
    t, _ = tool()
    args = {"mode": "design", "voice_description": DESC, "text": TEXT, "name": "x",
            "output_dir": str(tmp_path)}
    assert t.execute(args).success
    assert not t.execute(args).success


def test_design_rejects_short_text(tmp_path):
    t, fake = tool()
    r = t.execute({"mode": "design", "voice_description": DESC, "text": "too short", "name": "x",
                   "output_dir": str(tmp_path)})
    assert not r.success and fake.calls == []


def test_save_returns_voice_id():
    t, fake = tool()
    r = t.execute({"mode": "save", "generated_voice_id": "gen1", "name": "series_ben",
                   "voice_description": DESC})
    assert r.success and r.data["voice_id"] == "voice123"
    assert fake.calls[0][1]["generated_voice_id"] == "gen1"
