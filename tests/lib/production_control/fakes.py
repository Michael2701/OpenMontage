"""Helpers for production-control tests: an isolated controlled project, test signing identities, fake paid tools.

Test identities are created per test with ssh-keygen; they never touch the owner's real key or trust anchor. The trust
anchor is a user-writable file accepted only because OPENMONTAGE_CONTROL_INSECURE_TEST=1 (in-process only).
"""
from __future__ import annotations

import datetime as dt
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lib.production_control import contract
from tools.base_tool import BaseTool, ToolResult, ToolRuntime

NOW = dt.datetime.now(dt.timezone.utc)


def t(days: float = 0) -> str:
    return contract.iso(NOW + dt.timedelta(days=days))


def keypair(path: Path) -> str:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path), "-C", "test"], check=True)
    return (path.with_suffix(".pub") if path.suffix else Path(str(path) + ".pub")).read_text().strip()


CALLS: list[dict[str, Any]] = []


class FakePaidVideo(BaseTool):
    """A provider-billed video tool double: records every call that reaches the 'provider'."""

    name = "fake_paid_video"
    capability = "video_generation"
    runtime = ToolRuntime.API
    mode = "ok"   # ok | fail | presubmit_refusal | raise
    actual = None

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        if self.mode == "presubmit_refusal":
            return ToolResult(success=False, error="invalid", data={"provider_submitted": False})
        CALLS.append(dict(inputs))
        if self.mode == "raise":
            raise TimeoutError("network died after submit")
        if self.mode == "fail":
            return ToolResult(success=False, error="provider failed")
        out = Path(inputs["output_path"])
        out.parent.mkdir(parents=True, exist_ok=True)
        data = b"video:" + Path(inputs["image"]).read_bytes() if inputs.get("image") else b"video"
        out.write_bytes(data)
        return ToolResult(success=True, artifacts=[str(out)], data={"credits": self.actual})

    def control_actual_charge(self, result: ToolResult, resource: str):
        return (result.data or {}).get("credits")


class FakePaidTTS(BaseTool):
    name = "fake_paid_tts"
    capability = "tts"
    runtime = ToolRuntime.API

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        CALLS.append(dict(inputs))
        out = Path(inputs["output_path"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"audio")
        return ToolResult(success=True, artifacts=[str(out)], cost_usd=0.3)


class FakeFreeTool(BaseTool):
    name = "fake_free_render"
    capability = "video_post"
    runtime = ToolRuntime.LOCAL

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        CALLS.append(dict(inputs))
        return ToolResult(success=True)


class Project:
    """A controlled project on disk plus a signing helper."""

    def __init__(self, root: Path, keydir: Path, monkeypatch: pytest.MonkeyPatch):
        self.root = root
        self.keydir = keydir
        self.mp = monkeypatch
        keydir.mkdir(parents=True, exist_ok=True)
        self.key = keydir / "owner"
        pub = keypair(self.key)
        self.agent_key = keydir / "agent"
        self.agent_pub = keypair(self.agent_key)
        self.anchor = keydir / "allowed_signers"
        self.anchor.write_text(f"owner {pub}\n")
        monkeypatch.setenv("OPENMONTAGE_CONTROL_INSECURE_TEST", "1")
        monkeypatch.setenv("OPENMONTAGE_CONTROL_TEST_ANCHOR", str(self.anchor))
        monkeypatch.delenv("OPENMONTAGE_CONTROLLED_PROJECT", raising=False)
        monkeypatch.delenv("OPENMONTAGE_CONTROL_TEST_MACHINE_POLICY", raising=False)
        (root / ".fcc/owner").mkdir(parents=True)
        (root / "frames").mkdir()
        (root / "frames/sh01.png").write_bytes(b"frame-one")
        (root / "frames/sh02.png").write_bytes(b"frame-two")
        (root / "specs").mkdir()
        (root / "specs/sh01.gen.json").write_text('{"prompt": "a"}')
        self.write_json(".fcc/project.json", {"schema": "fcc.project@1", "project_id": "test-film",
                                              "consent": {"required": True}})
        self.bindings = {
            "schema": "fcc.bindings@1",
            "capabilities": {
                "generation.video.submit": {"cost_class": "paid", "entry": {"instrument": "openmontage"},
                                            "cost": {"resource": "credits", "fixed": 40,
                                                     "raise_from": ["max_credits_estimate"]},
                                            "requires": ["authorization", "reference_lock", "budget",
                                                         "retry_limit", "consent"]},
                "generation.image.submit": {"cost_class": "paid", "entry": {"instrument": "openmontage"},
                                            "cost": {"resource": "credits", "fixed": 8},
                                            "requires": ["authorization", "budget", "retry_limit"]},
                "generation.audio.voice": {"cost_class": "paid", "entry": {"instrument": "openmontage"},
                                           "cost": {"resource": "usd", "fixed": 0.5},
                                           "requires": ["authorization", "budget", "retry_limit"]},
            },
            "instrument": {"name": "openmontage",
                           "unit_rules": [{"input": "shot_id", "pattern": r"tst-(sc\d+)-(sh\d+)", "unit": "{1}/{2}"}]},
        }
        self.write_json(".fcc/bindings.json", self.bindings)

    # -------------------------------------------------------------- files
    def write_json(self, rel: str, obj: Any) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(obj, indent=2, sort_keys=True))
        return p

    def sha(self, rel: str) -> str:
        return contract.sha256_file(self.root / rel)

    # -------------------------------------------------------------- records
    def sign(self, kind: str, data: dict[str, Any], key: Path | None = None, name: str | None = None) -> Path:
        base = {"type": kind, "schema": f"fcc.{kind}@1", "project_id": "test-film", "principal": "owner",
                "issued_at": t(-1), "statement": "test"}
        base.update(data)
        d = {"approval": "approvals", "delegation": "delegations", "revocation": "revocations",
             "consent": "consent"}[kind]
        p = self.write_json(f".fcc/owner/{d}/{name or base['id']}.json", base)
        contract.sign_file(p, key or self.key, kind)
        return p

    def approve_config(self, rid: str = "cfg-1", issued: str | None = None) -> Path:
        return self.sign("approval", {"id": rid, "issued_at": issued or t(-1),
                                      "subject": {"unit": "*", "kind": "config"},
                                      "artifacts": [{"path": f, "sha256": self.sha(f)}
                                                    for f in (".fcc/bindings.json", ".fcc/project.json")]})

    def delegate(self, rid: str = "del-1", **kw: Any) -> Path:
        data = {"id": rid, "issued_at": t(-1), "expires_at": t(3), "scope": {"units": ["sc01/*"]},
                "permitted_operations": ["generation.video.submit", "generation.image.submit",
                                         "generation.audio.voice"],
                "budget": {"unit": "credits", "limit": 100}, "retry_limit": 2, "reference_lock": "delegated",
                "reserved_decisions": ["final acceptance"]}
        data.update(kw)
        return self.sign("delegation", data)

    def lock(self, unit: str, rels: list[str], identities: list[str] | None = None) -> Path:
        rec = {"schema": "fcc.lock@1", "unit": unit, "artifacts": [{"path": r, "sha256": self.sha(r)} for r in rels]}
        if identities is not None:
            rec["identities"] = identities
        return self.write_json(f"state/locks/{unit.replace('/', '__')}.json", rec)

    def standard(self) -> "Project":
        self.approve_config()
        self.delegate()
        self.lock("sc01/sh01", ["frames/sh01.png", "specs/sh01.gen.json"], identities=[])
        return self

    def video_inputs(self, shot: str = "sh01", **kw: Any) -> dict[str, Any]:
        d = {"shot_id": f"tst-sc01-{shot}", "image": str(self.root / f"frames/{shot}.png"),
             "output_path": str(self.root / f"media/{shot}.mp4"), "prompt": "a"}
        d.update(kw)
        return d


