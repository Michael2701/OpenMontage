"""Operating mode and the controlled-project contract (ADR-0020).

Modes:
  standalone           no machine policy and no controlled project: OpenMontage behaves exactly as before.
  controlled/in-process  the guard runs in the calling process (same OS user as the agent); integrity is best-effort.
  controlled/broker    paid tools run inside the broker (a separate OS user holding credentials and state).

Control can only be ADDED by the caller's environment, never removed: the root-owned machine policy and a project's
``.fcc/project.json`` are always honoured, whatever the environment says.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .contract import STRICT_ANCHOR, sha256_file, user_can_modify

MACHINE_POLICY = Path("/etc/openmontage/production-control.json")
PROJECT_FILE = ".fcc/project.json"
BINDINGS_FILE = ".fcc/bindings.json"
CONFIG_FILES = (".fcc/bindings.json", ".fcc/project.json")
ENV_PROJECT = "OPENMONTAGE_CONTROLLED_PROJECT"
ENV_INSECURE_TEST = "OPENMONTAGE_CONTROL_INSECURE_TEST"     # "1": allow a user-writable test anchor (in-process only)
ENV_TEST_ANCHOR = "OPENMONTAGE_CONTROL_TEST_ANCHOR"
ENV_TEST_POLICY = "OPENMONTAGE_CONTROL_TEST_MACHINE_POLICY"  # tests: an ADDITIONAL policy file (adds control only)


class ConfigError(Exception):
    pass


@dataclass
class MachinePolicy:
    path: Path
    data: dict[str, Any]
    ok: bool
    problem: str = ""
    trusted: bool = True       # root-owned file (False only for the test-only additional policy)

    @property
    def broker_socket(self) -> str | None:
        b = self.data.get("broker") or {}
        return b.get("socket") if isinstance(b, dict) else None

    @property
    def anchor(self) -> Path:
        return Path(self.data.get("trust_anchor") or STRICT_ANCHOR)


def _read_policy(path: Path, trusted: bool) -> MachinePolicy:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return MachinePolicy(path, {}, False, f"unreadable machine policy {path}: {e}", trusted)
    if not isinstance(data, dict) or data.get("schema") != "openmontage.production_control@1":
        return MachinePolicy(path, {}, False, f"{path}: schema must be openmontage.production_control@1", trusted)
    if trusted:
        try:
            for p in [path] + list(path.resolve().parents):
                if os.getuid() != 0 and user_can_modify(p):
                    return MachinePolicy(path, data, False, f"{p} is modifiable by the current user; the machine "
                                                            "policy must be root-owned", trusted)
        except FileNotFoundError:
            return MachinePolicy(path, data, False, f"{path} disappeared", trusted)
    return MachinePolicy(path, data, True, "", trusted)


def machine_policy() -> MachinePolicy | None:
    """The root-owned policy, or (tests) an additional policy that can only add control."""
    if MACHINE_POLICY.exists() or MACHINE_POLICY.is_symlink():
        return _read_policy(MACHINE_POLICY, trusted=True)
    extra = os.environ.get(ENV_TEST_POLICY)
    if extra:
        mp = _read_policy(Path(extra), trusted=False)
        return mp
    return None


def find_project_root(start: Path) -> Path | None:
    try:
        p = start.resolve()
    except (OSError, ValueError, RuntimeError):
        return None
    for cand in [p] + list(p.parents):
        # a `.fcc/` directory marks a controlled project even when project.json is missing or damaged: loading it
        # then fails and paid calls are refused (deleting project.json must not switch control off)
        try:
            if (cand / PROJECT_FILE).is_file() or (cand / ".fcc").is_dir():
                return cand
        except (OSError, ValueError):
            continue
    return None


def _looks_like_path(s: str) -> bool:
    """Free text (prompts, narration) is not a path: no newline, bounded length, every component a legal name."""
    if not ("/" in s or s.startswith(".")) or s.startswith(("http://", "https://", "data:")):
        return False
    if len(s) > 4096 or "\n" in s or "\x00" in s:
        return False
    return all(len(part.encode("utf-8", "surrogateescape")) <= 255 for part in s.split("/"))


def _path_values(obj: Any, depth: int = 0) -> list[str]:
    if depth > 6:
        return []
    if isinstance(obj, str):
        return [obj] if _looks_like_path(obj) else []
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _path_values(v, depth + 1)]
    if isinstance(obj, (list, tuple)):
        return [s for v in obj for s in _path_values(v, depth + 1)]
    return []


def attribute_project(inputs: dict[str, Any], ctx: dict[str, Any], cwd: Path | None) -> Path | None:
    """The controlled project a call belongs to: explicit context, environment, input paths, then the cwd."""
    for explicit in (ctx.get("project_root"), os.environ.get(ENV_PROJECT)):
        if explicit:
            root = find_project_root(Path(explicit))
            if root is None:
                raise ConfigError(f"{explicit} is named as a controlled project but has no {PROJECT_FILE}")
            return root
    for s in _path_values(inputs):
        p = Path(s)
        if not p.is_absolute():
            if cwd is None:
                continue
            p = cwd / p
        try:
            root = find_project_root(p.parent if not p.is_dir() else p)
        except (OSError, ValueError):
            continue
        if root is not None:
            return root
    return find_project_root(cwd) if cwd is not None else None


@dataclass
class ControlledProject:
    root: Path
    data: dict[str, Any]
    bindings: dict[str, Any]
    problems: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return str(self.data["project_id"])

    @property
    def owner_store(self) -> Path:
        return self.root / self.data.get("owner_store", ".fcc/owner")

    @property
    def locks_dir(self) -> Path:
        return self.root / self.data.get("locks_dir", "state/locks")

    @property
    def review_ledger(self) -> Path:
        return self.root / ".fcc/ledger/reviews.jsonl"

    @property
    def control_db(self) -> Path:
        return self.root / ".fcc/instrument/control.db"

    @property
    def instrument(self) -> dict[str, Any]:
        v = self.bindings.get("instrument") or {}
        return v if isinstance(v, dict) else {}

    def capability(self, name: str) -> dict[str, Any] | None:
        c = (self.bindings.get("capabilities") or {}).get(name)
        return c if isinstance(c, dict) else None

    def config_hashes(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for f in CONFIG_FILES:
            p = self.root / f
            out[f] = sha256_file(p) if p.is_file() else None
        return out


def load_project(root: Path) -> ControlledProject:
    try:
        data = json.loads((root / PROJECT_FILE).read_text(encoding="utf-8"))
        bindings = json.loads((root / BINDINGS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"controlled project {root}: {e}") from e
    if not isinstance(data, dict) or data.get("schema") != "fcc.project@1" or not data.get("project_id"):
        raise ConfigError(f"{root / PROJECT_FILE}: schema must be fcc.project@1 with project_id")
    if not isinstance(bindings, dict) or bindings.get("schema") != "fcc.bindings@1":
        raise ConfigError(f"{root / BINDINGS_FILE}: schema must be fcc.bindings@1")
    if not isinstance(bindings.get("capabilities", {}), dict):
        raise ConfigError("bindings.capabilities must be a mapping")
    return ControlledProject(root, data, bindings)


def resolve_anchor(mp: MachinePolicy | None) -> tuple[Path, str, bool]:
    """(anchor, policy, insecure_test). A root machine policy fixes the anchor; test anchors are in-process only."""
    if mp is not None and mp.trusted:
        return mp.anchor, "strict", False
    if os.environ.get(ENV_INSECURE_TEST) == "1" and os.environ.get(ENV_TEST_ANCHOR):
        return Path(os.environ[ENV_TEST_ANCHOR]), "user", True
    return STRICT_ANCHOR, "strict", False
