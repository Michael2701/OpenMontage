"""Close every operation that will never report its end: every operation must end with a notice and an analytics
record; no record may stay open.

A tool call writes a `start` event and, only if its process survives, a `finish`/`error` event (tools/base_tool.py,
upstream-owned — not edited here). A killed process leaves the attempt RUNNING forever, which corrupts time and
attempt metrics. This collector runs at the end of every sync and closes such attempts with an explicit terminal
state — status CANCELLED, failure_kind 'technical', reason 'aborted: …' — and appends one line per closure to
analytics/notifications.jsonl, the log Claude reads after every sync. Nothing is guessed silently:

- comfyui_* tools: the ComfyUI server is asked directly. If its queue is empty (nothing running or pending) and the
  attempt started more than GRACE_S ago, the call cannot still be running → aborted.
- every other tool: aborted when older than its maximum runtime (MAX_RUNTIME_S per tool, default DEFAULT_MAX_S).
- Kling jobs are NOT reaped: a generation keeps running on Kling's side after our process dies and is resumed from
  the jobs ledger. Those are reported as 'pending on provider' in the notification log instead, once per sync.

A late `finish` event still wins: the tool_events collector upserts the real end state over the aborted one.
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone

from .. import db

GRACE_S = 120
DEFAULT_MAX_S = 6 * 3600
MAX_RUNTIME_S = {"comfyui_qwen_image": 3 * 3600, "kling_cli_video": 3 * 3600, "davinci_resolve": 6 * 3600}


def _comfy_idle() -> bool | None:
    from lib.comfyui_client import ConfiguredComfyUIClient
    url = ConfiguredComfyUIClient(capability="image").server_url + "/queue"
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            q = json.load(r)
        return not q.get("queue_running") and not q.get("queue_pending")
    except Exception:
        return None                                       # server down: fall back to the runtime limit


def _notify(rec: dict) -> None:
    from .pipeline import ANALYTICS
    ANALYTICS.mkdir(parents=True, exist_ok=True)
    with (ANALYTICS / "notifications.jsonl").open("a") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def reap(con, now: datetime | None = None, comfy_idle=_comfy_idle) -> int:
    now = now or datetime.now(timezone.utc)
    rows = con.execute("SELECT id, natural_key, provider, provenance, started_at, output_path FROM attempt "
                       "WHERE status IN ('RUNNING','QUEUED') AND source='tool_events'").fetchall()
    idle = None
    n = 0
    with db.tx(con):
        for r in rows:
            try:
                started = datetime.fromisoformat(str(r["started_at"]).replace("Z", "+00:00"))
            except Exception:
                continue
            age = (now - started).total_seconds()
            tool = (r["provenance"] or "").rsplit("(", 1)[-1].rstrip(")") if r["provenance"] else ""
            reason = None
            if tool.startswith("comfyui") and age > GRACE_S:
                if idle is None:
                    idle = comfy_idle()
                if idle:
                    reason = f"aborted: no finish event and the ComfyUI queue is empty ({int(age)} s after start)"
            if reason is None and age > MAX_RUNTIME_S.get(tool, DEFAULT_MAX_S):
                reason = f"aborted: no finish event within the {tool or 'tool'} runtime limit ({int(age)} s)"
            if not reason:
                continue
            end = (started + timedelta(seconds=min(age, MAX_RUNTIME_S.get(tool, DEFAULT_MAX_S))))
            con.execute("UPDATE attempt SET status='CANCELLED', failure_kind='technical', rejection_reason=?, "
                        "finished_at=COALESCE(finished_at, ?), duration_basis='unknown', updated_at=? WHERE id=?",
                        (reason, end.strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y-%m-%dT%H:%M:%SZ"), r["id"]))
            _notify({"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": "aborted", "attempt": r["natural_key"],
                     "tool": tool, "output_path": r["output_path"], "reason": reason})
            n += 1
        # provider-side jobs still open after 30 min: one notice per job (not one per sync)
        from .pipeline import ANALYTICS
        seen = set()
        nf = ANALYTICS / "notifications.jsonl"
        if nf.exists():
            for line in nf.read_text().splitlines():
                try:
                    j = json.loads(line)
                except Exception:
                    continue
                if j.get("kind") == "pending_on_provider":
                    seen.add(j.get("attempt"))
        for k, st in con.execute("SELECT natural_key, started_at FROM attempt WHERE provider='kling' AND "
                                 "status IN ('RUNNING','QUEUED')").fetchall():
            try:
                age = (now - datetime.fromisoformat(str(st).replace("Z", "+00:00"))).total_seconds()
            except Exception:
                continue
            if age > 1800 and k not in seen:
                _notify({"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": "pending_on_provider", "attempt": k,
                         "action": "resume polling with the same kling_cli_video inputs (the ledger keeps the id)"})
    return n
