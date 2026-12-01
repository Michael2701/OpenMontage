"""python -m lib.production_control <command>

  status    [--project ROOT] [--json]       mode, authority, budget consumption, open reservations
  doctor    [--project ROOT] [--json]       readiness: what blocks controlled paid production (exit 2 = blockers)
  classify  [--json]                        billing class and default operation of every registered tool
  reconcile OP_ID [--project ROOT]          unknown/reserved → failed (charged). Never frees budget.
  release   OP_ID [--project ROOT]          free a reservation; needs a signed owner `reconciliation` approval
  serve     --socket S --state DIR [--anchor A] [--insecure-test]   run the broker (as its dedicated user)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import broker, contract, guard
from .policy import ConfigError, find_project_root, load_project, machine_policy, resolve_anchor
from .store import Store, StoreError


def _root(args: argparse.Namespace) -> Path:
    r = find_project_root(Path(args.project or os.environ.get("OPENMONTAGE_CONTROLLED_PROJECT") or Path.cwd()))
    if r is None:
        raise SystemExit("not inside a controlled project (no .fcc/project.json)")
    return r


def _out(obj: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, default=str))
        return
    for k, v in obj.items():
        print(f"{k}: {json.dumps(v, default=str) if isinstance(v, (dict, list)) else v}")


def cmd_status(args: argparse.Namespace) -> int:
    root = _root(args)
    mp = machine_policy()
    if mp is not None and mp.ok and mp.broker_socket:
        r = broker.request(mp.broker_socket, {"op": "status", "project_root": str(root)})
        _out({"mode": "controlled/broker", **r}, args.json)
        return 0 if r.get("ok") else 2
    p = load_project(root)
    anchor, pol, insecure = resolve_anchor(mp)
    st = Store(p.control_db)
    try:
        a = guard.load_authority(p, st, anchor) if contract.check_anchor(anchor, pol).ok else None
        out = {"mode": "controlled/in-process", "project_id": p.id, "store": str(p.control_db),
               "anchor": f"{anchor} ({pol}{', INSECURE TEST' if insecure else ''})",
               "valid_records": sorted(f"{r.kind}:{r.id}{' (remembered)' if r.remembered else ''}"
                                       for r in a.records) if a else "anchor rejected",
               "revoked": a.revoked if a else {}, "summary": st.summary(p.id), "units": st.summary(p.id)["units"],
               "open": [dict(r) for r in st.reservations(p.id) if r["state"] in ("reserved", "unknown")]}
    finally:
        st.close()
    _out(out, args.json)
    return 0


def _check(name: str, ok: bool, detail: str, blocker: bool = True) -> dict[str, Any]:
    return {"check": name, "ok": ok, "severity": "ok" if ok else ("BLOCKER" if blocker else "recommendation"),
            "detail": detail}


def doctor(project: Path | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    mp = machine_policy()
    if mp is None:
        out.append(_check("machine policy", False, f"{'/etc/openmontage/production-control.json'} absent: "
                          "control applies only inside controlled projects (in-process mode); no broker", True))
    else:
        out.append(_check("machine policy", mp.ok and mp.trusted, mp.problem or
                          ("root-owned" if mp.trusted else "test-only additional policy (not root-owned)")))
    anchor, pol, insecure = resolve_anchor(mp)
    a = contract.check_anchor(anchor, pol)
    out.append(_check("trust anchor", a.ok and not insecure, f"{anchor}: {a.reason}"))
    try:
        r = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=5)
        nopw = r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        nopw = False
    out.append(_check("no passwordless sudo for this user", not nopw,
                      "non-interactive sudo works for this user: any OS-level protection (broker user, root-owned "
                      "anchor and policy) can be undone by code running as this user" if nopw else "sudo needs a password"))
    creds = [Path.home() / ".kling/.credentials", Path(__file__).resolve().parents[2] / ".env"]
    readable = [str(c) for c in creds if c.exists() and os.access(c, os.R_OK)]
    keys = [k for k in os.environ if k.endswith(("_API_KEY", "_TOKEN", "_SECRET", "_KEY")) and os.environ[k]
            and not k.startswith("CLAUDE")]
    out.append(_check("provider credentials not readable by this user", not readable and not keys,
                      ("readable: " + ", ".join(readable + keys)) if (readable or keys) else "none readable"
                      + " — direct provider access from this account is not possible"))
    if mp is not None and mp.ok and mp.broker_socket:
        r = broker.request(mp.broker_socket, {"op": "ping"}, timeout=5)
        out.append(_check("broker reachable and separate", bool(r.get("ok")) and r.get("uid") != os.getuid()
                          and not r.get("insecure_test"), json.dumps(r)))
    else:
        out.append(_check("broker", False, "no broker configured: paid calls run in-process (same OS user as the "
                          "agent). Acceptable for supervised sessions; a blocker for delegated autonomous spend."))
    if shutil.which("ssh-keygen") is None:
        out.append(_check("ssh-keygen", False, "OpenSSH >= 8.2 needed to verify owner signatures"))
    if project is not None:
        try:
            p = load_project(project)
            out.append(_check("controlled project", True, f"{p.id} at {p.root}"))
            st = Store(p.control_db)
            try:
                if a.ok:
                    auth = guard.load_authority(p, st, anchor)
                    from .contract import now_utc
                    ok, why = guard.config_check(p, auth, now_utc())
                    out.append(_check("owner-approved configuration", ok, why))
                    dels = [r for r in auth.of("delegation") if not guard._record_state(r, auth, now_utc())]
                    out.append(_check("usable delegation", bool(dels), ", ".join(r.id for r in dels) or
                                      "none (paid work needs a signed delegation or per-unit approval)", False))
                opn = [r["op_id"] for r in st.reservations(p.id) if r["state"] in ("reserved", "unknown")]
                out.append(_check("no unreconciled operations", not opn, ", ".join(opn) or "none", False))
            finally:
                st.close()
            caps = (p.bindings.get("capabilities") or {})
            paid = [k for k, v in caps.items() if isinstance(v, dict) and v.get("cost_class") == "paid"]
            nocost = [k for k in paid if not isinstance(caps[k].get("cost"), dict)]
            out.append(_check("paid bindings have cost models", not nocost, ", ".join(nocost) or f"{len(paid)} paid"))
        except (ConfigError, StoreError) as e:
            out.append(_check("controlled project", False, str(e)))
    return out


def cmd_doctor(args: argparse.Namespace) -> int:
    root = find_project_root(Path(args.project)) if args.project else find_project_root(Path.cwd())
    res = doctor(root)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        for r in res:
            print(f"[{r['severity']:>14}] {r['check']}: {r['detail']}")
    return 2 if any(r["severity"] == "BLOCKER" for r in res) else 0


def classify() -> list[dict[str, Any]]:
    from tools.tool_registry import registry

    registry.discover()
    rows = []
    for name in sorted(registry._tools) if hasattr(registry, "_tools") else []:
        t = registry._tools[name]
        rows.append({"tool": name, "billing": guard.billing_class(t), "explicit": bool(getattr(t, "billing", "")),
                     "runtime": getattr(getattr(t, "runtime", None), "value", ""), "capability": t.capability,
                     "default_operation": guard.DEFAULT_OPERATIONS.get(t.capability, f"paid.{t.capability}")
                     if guard.billing_class(t) == "paid" else None})
    return rows


def cmd_classify(args: argparse.Namespace) -> int:
    rows = classify()
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for r in rows:
            print(f"{r['billing']:>10}  {r['tool']:<32} {r['capability']:<22} {r['default_operation'] or ''}")
    return 0


def _local_settle(args: argparse.Namespace, release: bool) -> int:
    root = _root(args)
    mp = machine_policy()
    if mp is not None and mp.ok and mp.broker_socket:
        r = broker.request(mp.broker_socket, {"op": "release" if release else "reconcile", "op_id": args.op_id,
                                              "project_root": str(root)})
        print(json.dumps(r, indent=2, default=str))
        return 0 if r.get("ok") else 2
    p = load_project(root)
    anchor, pol, _ = resolve_anchor(mp)
    st = Store(p.control_db)
    try:
        if release:
            if not contract.check_anchor(anchor, pol).ok:
                raise SystemExit("trust anchor rejected")
            a = guard.load_authority(p, st, anchor)
            from .contract import now_utc
            ok = [r for r in a.of("approval") if r.data.get("subject", {}).get("kind") == "reconciliation"
                  and args.op_id in (r.data.get("releases") or []) and not guard._record_state(r, a, now_utc())]
            if not ok:
                print(f"refused: releasing {args.op_id} needs a signed owner approval of kind `reconciliation` "
                      "listing it in `releases`", file=sys.stderr)
                return 2
            row = st.settle(args.op_id, "released", None, {"released_by": ok[0].id},
                            allow_from=("unknown", "reserved", "failed"))
        else:
            row = st.settle(args.op_id, "failed", None, {"reconciled": "charged (budget stays consumed)"},
                            allow_from=("unknown", "reserved"))
        print(json.dumps(dict(row), indent=2, default=str))
        return 0
    except StoreError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    finally:
        st.close()


def cmd_serve(args: argparse.Namespace) -> int:
    anchor = Path(args.anchor) if args.anchor else contract.STRICT_ANCHOR
    cfg = broker.BrokerConfig(Path(args.socket), Path(args.state), anchor,
                              "user" if args.insecure_test else "strict", insecure_test=args.insecure_test,
                              outbox_dir=Path(args.outbox) if args.outbox else None)
    srv = broker.serve(cfg)
    print(f"broker serving on {args.socket} (uid {os.getuid()}{', INSECURE TEST' if args.insecure_test else ''})",
          flush=True)
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m lib.production_control")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("status", cmd_status), ("doctor", cmd_doctor)):
        sp = sub.add_parser(name)
        sp.add_argument("--project")
        sp.add_argument("--json", action="store_true")
        sp.set_defaults(fn=fn)
    sp = sub.add_parser("classify")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_classify)
    for name, rel in (("reconcile", False), ("release", True)):
        sp = sub.add_parser(name)
        sp.add_argument("op_id")
        sp.add_argument("--project")
        sp.set_defaults(fn=lambda a, rel=rel: _local_settle(a, rel))
    sp = sub.add_parser("serve")
    sp.add_argument("--socket", required=True)
    sp.add_argument("--state", required=True)
    sp.add_argument("--anchor")
    sp.add_argument("--outbox")
    sp.add_argument("--insecure-test", action="store_true")
    sp.set_defaults(fn=cmd_serve)
    args = ap.parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except (ConfigError, StoreError) as e:
        print(f"production_control: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
