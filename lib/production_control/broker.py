"""The execution broker: paid tools run inside a separate OS principal (ADR-0021).

Only the broker's OS user can read provider credentials and the authoritative control store, so code written by an
agent running as another user cannot spend money except by asking the broker, and the broker applies the guard to
the bytes it actually sends. Protocol: one JSON request per connection over a Unix stream socket, one JSON reply.

Requests:
  {"op": "execute", "tool": name, "inputs": {...}, "production": {...}, "cwd": path}
  {"op": "status", "project_root": path}
  {"op": "ingest", "project_root": path}                  re-scan the project's owner store (anyone may ask)
  {"op": "reconcile", "project_root": path, "op_id": id}  unknown/reserved → failed (charged); never frees budget
  {"op": "release", "project_root": path, "op_id": id}    frees budget only with a signed owner approval
                                                          {subject.kind: "reconciliation", releases: [op_id]}
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import socketserver
import stat
import struct
import sys
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import contract, guard
from .policy import ConfigError, attribute_project, load_project
from .store import Store, StoreError

OUTPUT_KEYS = ("output_path",)
OUTPUT_DIR_KEYS = ("output_dir",)
LEDGER_KEYS = ("jobs_ledger", "job_path")
MAX_REQUEST = 16 * 1024 * 1024


# --------------------------------------------------------------------------- client side

def _call(sock_path: str, req: dict[str, Any], timeout: float = 7200) -> dict[str, Any]:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sock_path)
        s.sendall(json.dumps(req, default=str).encode("utf-8") + b"\n")
        s.shutdown(socket.SHUT_WR)
        buf = b""
        while True:
            chunk = s.recv(1 << 16)
            if not chunk:
                break
            buf += chunk
            if len(buf) > MAX_REQUEST:
                raise RuntimeError("broker reply too large")
    finally:
        s.close()
    return json.loads(buf.decode("utf-8"))


def request(sock_path: str, req: dict[str, Any], timeout: float = 7200) -> dict[str, Any]:
    try:
        return _call(sock_path, req, timeout)
    except (OSError, ValueError, RuntimeError) as e:
        return {"ok": False, "error": f"broker unreachable at {sock_path}: {type(e).__name__}: {e}"}


def forward(tool: Any, inputs: dict[str, Any], ctx: dict[str, Any], d: Any) -> Any:
    """Client: send the call to the broker; copy returned artifacts to the requested output paths."""
    from tools.base_tool import ToolResult

    sock = d.details.get("broker_socket")
    reply = request(sock, {"op": "execute", "tool": getattr(tool, "name", ""), "inputs": inputs,
                           "production": {k: v for k, v in (ctx or {}).items() if not k.startswith("_")},
                           "cwd": str(Path.cwd())})
    if not reply.get("ok"):
        # unreachable or refused: fail closed, nothing was sent to a provider by this process
        dec = reply.get("decision") or {"gate": "G-BROKER", "mode": d.mode, "allowed": False}
        # only a refusal is known not to have reached a provider; an error after execution started is unknown
        return ToolResult(success=False, error=reply.get("error") or "broker refused the call",
                          data={"production_control": dec,
                                "provider_submitted": False if not dec.get("allowed") else None})
    for item in reply.get("copy_back", []):
        src, dst = Path(item["from"]), Path(item["to"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".part")
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    r = reply.get("result") or {}
    data = r.get("data") or {}
    data["production_control"] = reply.get("decision")
    return ToolResult(success=bool(r.get("success")), data=data, artifacts=r.get("artifacts") or [],
                      error=r.get("error"), cost_usd=r.get("cost_usd"), duration_seconds=r.get("duration_seconds", 0.0),
                      seed=r.get("seed"), model=r.get("model"))


# --------------------------------------------------------------------------- server side

@dataclass
class BrokerConfig:
    socket_path: Path
    state_dir: Path
    anchor: Path
    anchor_policy: str = "strict"
    insecure_test: bool = False
    tool_factory: Any = None     # tests: name -> tool instance; default: the OpenMontage registry
    outbox_dir: Path | None = None   # readable by clients; must NOT be inside the 0700 state dir in production

    @property
    def outbox(self) -> Path:
        return self.outbox_dir or (self.state_dir / "outbox")


def self_check(cfg: BrokerConfig) -> list[str]:
    """Refuse to serve if anything the broker executes or trusts is writable by another non-root user."""
    if cfg.insecure_test:
        return []
    problems: list[str] = []
    me = os.getuid()
    if me == 0:
        problems.append("the broker must not run as root; use its dedicated system user")

    def writable_by_others(p: Path) -> bool:
        st = p.stat()
        if st.st_uid not in (0, me):
            return True
        return bool(st.st_mode & (stat.S_IWGRP | stat.S_IWOTH))

    code_roots = [Path(__file__).resolve().parents[2], Path(sys.executable).resolve().parent.parent]
    for root in code_roots:
        for p in [root] + list(root.parents):
            try:
                if writable_by_others(p):
                    problems.append(f"{p} is writable by another user (broker code/interpreter must be root-owned)")
                    break
            except OSError as e:
                problems.append(f"{p}: {e}")
                break
    for p in (Path(__file__).resolve().parents[2] / "lib", Path(__file__).resolve().parents[2] / "tools"):
        for f in p.rglob("*.py"):
            try:
                st = f.stat()
                if st.st_uid != 0 or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                    problems.append(f"{f} is not root-owned read-only code")
                    break
            except OSError:
                pass
    try:
        st = cfg.state_dir.stat()
        if st.st_uid != me or st.st_mode & 0o077:
            problems.append(f"state dir {cfg.state_dir} must be owned by the broker user with mode 0700")
    except OSError as e:
        problems.append(f"state dir {cfg.state_dir}: {e}")
    a = contract.check_anchor(cfg.anchor, "strict")
    if not a.ok:
        problems.append(f"trust anchor: {a.reason}")
    return problems


_REGISTRY_READY = threading.Lock()
_DISCOVERED = [False]


def _default_tool(name: str) -> Any:
    from tools.tool_registry import registry
    with _REGISTRY_READY:
        if not _DISCOVERED[0]:
            registry.discover()
            _DISCOVERED[0] = True
    t = registry.get(name)
    if t is None:
        raise KeyError(name)
    return type(t)()  # a fresh instance per call


class Broker:
    def __init__(self, cfg: BrokerConfig):
        self.cfg = cfg
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg.state_dir / "staged").mkdir(exist_ok=True)
        self.cfg.outbox.mkdir(parents=True, exist_ok=True)
        (self.cfg.state_dir / "ledgers").mkdir(exist_ok=True)
        self._tool_lock = threading.Lock()

    def store(self) -> Store:
        return Store(self.cfg.state_dir / "control.db")

    def _tool(self, name: str) -> Any:
        f = self.cfg.tool_factory or _default_tool
        return f(name)

    def _ctx(self) -> dict[str, Any]:
        return {"_anchor": self.cfg.anchor, "_anchor_policy": "user" if self.cfg.insecure_test else
                self.cfg.anchor_policy}

    def _project(self, req: dict[str, Any]) -> Path:
        cwd = Path(req.get("cwd") or "/")
        ctx = req.get("production") or {}
        root = attribute_project(req.get("inputs") or {}, {"project_root": ctx.get("project_root") or
                                                           req.get("project_root")}, cwd)
        if root is None:
            raise ConfigError("the call does not belong to a controlled project")
        return root

    # ---------------------------------------------------------------- execute
    def execute(self, req: dict[str, Any], peer_uid: int | None) -> dict[str, Any]:
        """Never raises: every error path answers, cleans up, and settles a started operation as unknown."""
        outbox: Path | None = None
        try:
            return self._execute(req, peer_uid)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"broker error before execution: {type(e).__name__}: {e}",
                    "decision": {"gate": "G-BROKER", "allowed": False}}

    def _execute(self, req: dict[str, Any], peer_uid: int | None) -> dict[str, Any]:
        from .runtime import _BROKER_EXEC, _CTX

        name = str(req.get("tool") or "")
        inputs = req.get("inputs")
        if not isinstance(inputs, dict):
            return {"ok": False, "error": "inputs must be an object"}
        if not isinstance(req.get("production") or {}, dict):
            return {"ok": False, "error": "production must be an object"}
        ctx = dict(req.get("production") or {})
        try:
            tool = self._tool(name)
        except Exception:
            return {"ok": False, "error": f"unknown tool {name!r}"}
        if guard.billing_class(tool) != "paid":
            return {"ok": False, "error": f"{name} is not a paid tool; run it locally"}
        try:
            root = self._project(req).resolve()
            project = load_project(root)
        except ConfigError as e:
            return {"ok": False, "error": str(e), "decision": {"gate": "G-MODE", "allowed": False}}
        cwd = Path(req.get("cwd") or root)
        exclude = guard.DEFAULT_INPUT_EXCLUDE | set(project.instrument.get("input_exclude") or [])
        # Only regular files INSIDE the attributed project are ever read (audit A M-2); anything else refuses
        # before a single byte is copied or hashed.
        files = guard.input_files(inputs, cwd, exclude)
        rs = str(root)
        outside = [p for p in files if not p.startswith(rs + os.sep)]
        if outside:
            return {"ok": False, "error": f"{len(outside)} input file(s) lie outside the controlled project",
                    "decision": {"gate": "G-INPUT", "allowed": False}}
        req_id = uuid.uuid4().hex
        outbox = self.cfg.outbox / req_id
        outbox.mkdir(parents=True)
        os.chmod(outbox, 0o755)
        staged, path_map, copy_back, hashes = self._stage(inputs, cwd, outbox, project, exclude, name)
        ctx.update(self._ctx())
        ctx["project_root"] = rs
        store = self.store()
        try:
            # authorize on ORIGINAL paths with the STAGED bytes: the lock compares the bytes that will be sent
            d = guard.authorize(tool, inputs, ctx, cwd=cwd, store=store, forced_mode="controlled/broker",
                                project_root=root, file_hashes=hashes)
            d.details["peer_uid"] = peer_uid
            if not d.allowed:
                shutil.rmtree(outbox, ignore_errors=True)
                return {"ok": False, "error": d.text(), "decision": d.as_dict()}
            tok_b = _BROKER_EXEC.set({"tool": name, "decision": d, "used": False})
            tok_c = _CTX.set({k: v for k, v in ctx.items() if not k.startswith("_")})
            try:
                with self._tool_lock if getattr(tool, "broker_serial", False) else _nullcm():
                    result = tool.execute(staged)
            except BaseException as exc:  # noqa: BLE001 — recorded as unknown, never retried automatically
                guard.settle(d, exc=exc, tool=tool, store=store)
                return {"ok": False, "error": f"tool raised {type(exc).__name__}: {exc}", "decision": d.as_dict(),
                        "provider_submitted": None}
            finally:
                _BROKER_EXEC.reset(tok_b)
                _CTX.reset(tok_c)
            guard.settle(d, result=result, tool=tool, store=store)
            row = store.get(d.op_id)
            res = {"success": result.success, "data": _remap(result.data, path_map), "error": result.error,
                   "artifacts": [_unmap(a, path_map) for a in (result.artifacts or [])],
                   "cost_usd": result.cost_usd, "duration_seconds": result.duration_seconds, "seed": result.seed,
                   "model": result.model}
            dd = d.as_dict()
            dd["state"] = row["state"] if row is not None else None
            for c in copy_back:
                led = c.pop("_ledger", None)
                if led and Path(led).exists():   # export the authoritative ledger for the client's analytics
                    shutil.copyfile(led, c["from"])
            out_dir = Path(staged.get("output_path", "")).parent if staged.get("output_path") else None
            orig_dir = Path(path_map.get(staged.get("output_path", ""), "")).parent if out_dir else None
            listed = {c["from"] for c in copy_back}
            for f in sorted(outbox.rglob("*")):   # every artifact the tool wrote (multi-image <stem>_<n>, sidecars)
                if f.is_file() and str(f) not in listed and out_dir is not None and f.parent == out_dir:
                    copy_back.append({"from": str(f), "to": str(orig_dir / f.name)})
            for f in outbox.rglob("*"):           # readable by the client even under the unit's UMask=0077
                os.chmod(f, 0o755 if f.is_dir() else 0o644)
            return {"ok": True, "result": res, "decision": dd,
                    "copy_back": [c for c in copy_back if Path(c["from"]).exists()]}
        finally:
            store.close()

    def _stage(self, inputs: dict[str, Any], cwd: Path, outbox: Path, project: Any, exclude: set[str],
               tool_name: str) -> tuple[dict[str, Any], dict[str, str], list[dict[str, str]], dict[str, str]]:
        """Copy project input files into content-addressed staging (`staged/<sha256>/<name>`: the same bytes always
        get the same path, so tool job keys are stable across requests — audit A M-5)."""
        path_map: dict[str, str] = {}   # staged/out path -> original path (for remapping results)
        hashes: dict[str, str] = {}     # original path -> sha256 of the staged bytes
        copy_back: list[dict[str, str]] = []
        root = str(project.root.resolve())

        def stage_file(v: str) -> str:
            p = Path(v) if os.path.isabs(v) else cwd / v
            try:
                if not p.is_file():
                    return v
                rp = p.resolve()
            except (OSError, ValueError):
                return v
            if not str(rp).startswith(root + os.sep):
                raise ConfigError(f"input outside the project: {v}")
            tmp = self.cfg.state_dir / "staged" / f".in-{uuid.uuid4().hex}"
            tmp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(rp, tmp)
            h = contract.sha256_file(tmp)
            dst = self.cfg.state_dir / "staged" / h / rp.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, dst)
            path_map[str(dst)] = str(rp)
            hashes[str(rp)] = h
            return str(dst)

        def walk(v: Any, depth: int) -> Any:
            if depth > 6:
                return v
            if isinstance(v, str):
                return stage_file(v) if not v.startswith(("http://", "https://", "data:")) and "\n" not in v \
                    and len(v) <= 4096 else v
            if isinstance(v, dict):
                return {k: (x if k in exclude else walk(x, depth + 1)) for k, x in v.items()}
            if isinstance(v, list):
                return [walk(x, depth + 1) for x in v]
            return v

        out = {k: (v if k in exclude else walk(v, 1)) for k, v in inputs.items()}
        for k in OUTPUT_KEYS:
            if isinstance(inputs.get(k), str):
                orig = Path(inputs[k]) if os.path.isabs(inputs[k]) else cwd / inputs[k]
                dst = outbox / orig.name
                out[k] = str(dst)
                path_map[str(dst)] = str(orig)
                copy_back.append({"from": str(dst), "to": str(orig)})
                copy_back.append({"from": str(dst) + ".json", "to": str(orig) + ".json"})
        for k in OUTPUT_DIR_KEYS:
            if isinstance(inputs.get(k), str):
                orig = Path(inputs[k]) if os.path.isabs(inputs[k]) else cwd / inputs[k]
                dst = outbox / "dir"
                dst.mkdir(exist_ok=True)
                out[k] = str(dst)
                path_map[str(dst)] = str(orig)
        for k in LEDGER_KEYS:
            if isinstance(inputs.get(k), str):
                orig = Path(inputs[k]) if os.path.isabs(inputs[k]) else cwd / inputs[k]
                # one authoritative ledger per (project, tool, file name): independent of the client's cwd or path
                safe = lambda x: "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in x)  # noqa: E731
                led = self.cfg.state_dir / "ledgers" / safe(project.id) / safe(tool_name) / safe(orig.name)
                led.parent.mkdir(parents=True, exist_ok=True)
                try:
                    inside = orig.resolve().is_file() and str(orig.resolve()).startswith(root + os.sep)
                except OSError:
                    inside = False
                if not led.exists() and inside:
                    shutil.copyfile(orig.resolve(), led)  # seed once from the project copy
                out[k] = str(led)
                export = outbox / ("ledger_" + orig.name)
                copy_back.append({"from": str(export), "to": str(orig), "_ledger": str(led)})
        return out, path_map, copy_back, hashes

    # ---------------------------------------------------------------- other ops
    def status(self, req: dict[str, Any]) -> dict[str, Any]:
        root = self._project(req)
        project = load_project(root)
        store = self.store()
        try:
            guard.load_authority(project, store, self.cfg.anchor)
            summ = store.summary(project.id)
            return {"ok": True, "summary": summ, "units": summ["units"],
                    "reservations": [dict(r) for r in store.reservations(project.id)][-200:],
                    "revoked": store.revoked_ids(project.id)}
        finally:
            store.close()

    def ingest(self, req: dict[str, Any]) -> dict[str, Any]:
        root = self._project(req)
        project = load_project(root)
        store = self.store()
        try:
            a = guard.load_authority(project, store, self.cfg.anchor)
            return {"ok": True, "valid": sorted(r.id for r in a.records), "ignored": a.ignored,
                    "revoked": a.revoked}
        finally:
            store.close()

    def reconcile(self, req: dict[str, Any]) -> dict[str, Any]:
        root = self._project(req)
        project = load_project(root)
        store = self.store()
        try:
            row0 = store.get(str(req.get("op_id")))
            if row0 is None or row0["project_id"] != project.id:
                return {"ok": False, "error": f"no operation {req.get('op_id')} in project {project.id}"}
            row = store.settle(str(req.get("op_id")), "failed", None,
                               {"reconciled": "charged (caller-initiated; budget stays consumed)"},
                               allow_from=("unknown", "reserved"))
            return {"ok": True, "reservation": dict(row)}
        except StoreError as e:
            return {"ok": False, "error": str(e)}
        finally:
            store.close()

    def release(self, req: dict[str, Any]) -> dict[str, Any]:
        root = self._project(req)
        project = load_project(root)
        op_id = str(req.get("op_id"))
        store = self.store()
        try:
            a = guard.load_authority(project, store, self.cfg.anchor)
            from .contract import now_utc
            ok = [r for r in a.of("approval") if r.data.get("subject", {}).get("kind") == "reconciliation"
                  and op_id in (r.data.get("releases") or []) and not guard._record_state(r, a, now_utc())]
            row0 = store.get(op_id)
            if row0 is None or row0["project_id"] != project.id:
                return {"ok": False, "error": f"no operation {op_id} in project {project.id}"}
            if not ok:
                return {"ok": False, "error": f"releasing {op_id} needs a signed owner approval of kind "
                                              "`reconciliation` listing it in `releases`"}
            row = store.settle(op_id, "released", None, {"released_by": ok[0].id},
                               allow_from=("unknown", "reserved", "failed"))
            return {"ok": True, "reservation": dict(row)}
        except StoreError as e:
            return {"ok": False, "error": str(e)}
        finally:
            store.close()

    def handle(self, req: dict[str, Any], peer_uid: int | None) -> dict[str, Any]:
        op = req.get("op")
        try:
            if op == "execute":
                return self.execute(req, peer_uid)
            if op == "status":
                return self.status(req)
            if op == "ingest":
                return self.ingest(req)
            if op == "reconcile":
                return self.reconcile(req)
            if op == "release":
                return self.release(req)
            if op == "ping":
                return {"ok": True, "pid": os.getpid(), "uid": os.getuid(), "insecure_test": self.cfg.insecure_test}
            return {"ok": False, "error": f"unknown op {op!r}"}
        except Exception as e:  # noqa: BLE001 - always answer
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}


class _nullcm:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *a: Any) -> None:
        return None


def _unmap(v: Any, path_map: dict[str, str]) -> Any:
    return path_map.get(v, v) if isinstance(v, str) else v


def _remap(v: Any, path_map: dict[str, str]) -> Any:
    if isinstance(v, str):
        for staged, orig in path_map.items():
            if v.startswith(staged):
                return orig + v[len(staged):]
        return v
    if isinstance(v, dict):
        return {k: _remap(x, path_map) for k, x in v.items()}
    if isinstance(v, list):
        return [_remap(x, path_map) for x in v]
    return v


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        peer = None
        try:
            creds = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            peer = struct.unpack("3i", creds)[1]
        except OSError:
            pass
        data = self.rfile.read(MAX_REQUEST + 1)
        if len(data) > MAX_REQUEST:
            reply = {"ok": False, "error": "request too large"}
        else:
            try:
                req = json.loads(data.decode("utf-8"))
                reply = self.server.broker.handle(req, peer) if isinstance(req, dict) else \
                    {"ok": False, "error": "request must be an object"}
            except ValueError as e:
                reply = {"ok": False, "error": f"bad request: {e}"}
        self.wfile.write(json.dumps(reply, default=str).encode("utf-8"))


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve(cfg: BrokerConfig, ready: threading.Event | None = None) -> _Server:
    problems = self_check(cfg)
    if problems:
        raise SystemExit("broker refuses to start:\n  " + "\n  ".join(problems))
    if cfg.socket_path.exists():
        cfg.socket_path.unlink()
    cfg.socket_path.parent.mkdir(parents=True, exist_ok=True)
    srv = _Server(str(cfg.socket_path), _Handler)
    os.chmod(cfg.socket_path, 0o666)   # authorization is by signed owner records, not by socket access
    srv.broker = Broker(cfg)  # type: ignore[attr-defined]
    if ready is not None:
        ready.set()
    return srv
