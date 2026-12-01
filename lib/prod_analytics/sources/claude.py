"""Claude Code activity: tool executions, active turns and owner-wait gaps.

Sources:
* Session transcripts (~/.claude/projects/<project>/*.jsonl): every user prompt, assistant message, tool_use
  and tool_result carries a timestamp. This is the complete record (history and live), read incrementally.
* Hook log (analytics/claude_hooks.jsonl, written by `python -m lib.prod_analytics hook`): SessionStart/End,
  UserPromptSubmit and Stop. No per-tool hooks (they would slow every tool call); the Stop hook triggers sync.

Measured (basis 'actual'): tool execution intervals (tool_use -> tool_result).
Approximate: an active turn (prompt -> last assistant entry before the next prompt) includes model reasoning and
generation time, which Claude Code does not expose separately; owner-wait = gap between a turn's end and the next
prompt (the owner may not have been watching). Background tasks return immediately; their real work is captured
by tool events / ops records, not here.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from lib.paths import REPO_ROOT

from .. import db
from ..attrib import from_inputs
from .pipeline import ANALYTICS, place, to_utc

from lib import production_settings  # noqa: E402
# Claude Code keeps one transcript folder per working directory: <claude_projects_dir>/-<path with / and . as ->
TRANSCRIPTS = production_settings.path("analytics.claude_projects_dir") / ("-" + str(REPO_ROOT).strip("/").replace("/", "-").replace(".", "-"))
HOOK_LOG = ANALYTICS / "claude_hooks.jsonl"
OWNER_WAIT_MAX_S = 7 * 24 * 3600


def _secs(a: str, b: str) -> float:
    return round((datetime.fromisoformat(b.replace("Z", "+00:00")) - datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds(), 3)


def _is_prompt(e: dict) -> bool:
    if e.get("type") != "user" or e.get("isMeta") or e.get("isCompactSummary") or e.get("toolUseResult") is not None:
        return False
    c = (e.get("message") or {}).get("content")
    if isinstance(c, str):
        return not c.startswith("<") or c.startswith("<pasted_content")
    if isinstance(c, list):
        return any(b.get("type") == "text" for b in c if isinstance(b, dict)) and \
            not any(b.get("type") == "tool_result" for b in c if isinstance(b, dict))
    return False


def collect_transcripts(con, root: Path | None = None, since: str | None = None) -> int:
    """Claude session activity from `since` on (default: the active series' start, series_root.SINCE)."""
    from ..series_root import EXTRA_TRANSCRIPT_DIRS, SINCE
    since = since or SINCE
    roots = [root] if root else [TRANSCRIPTS, *EXTRA_TRANSCRIPT_DIRS]
    files = sorted(f for r in roots if r.exists() for f in r.rglob("*.jsonl"))
    n = 0
    for f in files:          # incl. <session>/subagents/*.jsonl (review finding #10)
        st = db.get_state(con, "claude_transcript", str(f))
        size = f.stat().st_size
        if st and st["offset"] == size:
            continue
        state = json.loads(st["digest"]) if st and st["digest"] else {"turn": None, "last": None, "tools": {}, "ctx": None}
        off = st["offset"] if st and st["offset"] is not None and st["offset"] <= size else 0
        with db.tx(con), f.open("rb") as fh:
            fh.seek(off)
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break
                off += len(raw)
                try:
                    e = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                n += _entry(con, e, state, _session_of(f), since)
            _close_turn(con, state, _session_of(f))   # the still-open turn up to now; overwritten when it really ends
            db.set_state(con, "claude_transcript", str(f), offset=off, digest=json.dumps(state))
    return n


def _session_of(f: Path) -> str:
    """Subagent transcripts (<session>/subagents/agent-x.jsonl) count under the parent session, with their own id."""
    return f"{f.parent.parent.name}/{f.stem}" if f.parent.name == "subagents" else f.stem


def _close_turn(con, state: dict, session: str) -> None:
    t = state.get("turn")
    if t and state.get("last") and state["last"] > t["start"]:
        uid = place(con, _attr(state.get("ctx")))[0]
        db.upsert_activity(con, f"turn:{session}:{t['id']}", category="claude_turn", label="active turn",
                           unit_id=uid, session_id=session, started_at=t["start"], finished_at=state["last"],
                           duration_s=_secs(t["start"], state["last"]), basis="approximate", source="claude_transcript")


def _attr(ctx):
    from ..attrib import Attribution
    return Attribution(**ctx) if ctx else Attribution()


def _entry(con, e: dict, state: dict, session: str, since: str = "") -> int:
    ts = to_utc(e.get("timestamp"))
    if not ts or ts < since:  # sessions before the series' start stay out
        return 0
    if _is_prompt(e):
        _close_turn(con, state, session)
        if state.get("last"):
            gap = _secs(state["last"], ts)
            if 0 < gap < OWNER_WAIT_MAX_S:
                db.upsert_activity(con, f"wait:{session}:{e.get('uuid')}", category="owner_wait", label="waiting for the owner",
                                   unit_id=place(con, _attr(state.get("ctx")))[0], session_id=session,
                                   started_at=state["last"], finished_at=ts, duration_s=gap, basis="approximate",
                                   source="claude_transcript")
        state["turn"] = {"id": e.get("uuid"), "start": ts}
        state["last"] = ts
        return 1
    if e.get("type") not in ("user", "assistant"):
        return 0
    state["last"] = ts
    content = (e.get("message") or {}).get("content")
    if not isinstance(content, list):
        return 0
    for b in content:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "tool_use":
            a = from_inputs(b.get("input"))
            if a.unit:
                state["ctx"] = {"unit": a.unit, "shot": a.shot, "clip": a.clip, "season": a.season}
            state["tools"][b["id"]] = {"name": b.get("name"), "start": ts,
                                       "ctx": state["ctx"] if a.unit else state.get("ctx")}
        elif b.get("type") == "tool_result" and b.get("tool_use_id") in state["tools"]:
            t = state["tools"].pop(b["tool_use_id"])
            uid = place(con, _attr(t.get("ctx")))[0]
            db.upsert_activity(con, f"ctool:{b['tool_use_id']}", category="claude_tool", label=t["name"], unit_id=uid,
                               session_id=session, started_at=t["start"], finished_at=ts,
                               duration_s=_secs(t["start"], ts), basis="actual", source="claude_transcript")
    return 1


def collect_usage(con, root: Path | None = None, since: str | None = None) -> int:
    """Token usage per model message, read incrementally with its own offsets (so transcripts ingested before this
    collector existed are backfilled once, then only new lines are read)."""
    from ..series_root import EXTRA_TRANSCRIPT_DIRS, SINCE
    since = since or SINCE
    roots = [root] if root else [TRANSCRIPTS, *EXTRA_TRANSCRIPT_DIRS]
    n = 0
    for f in sorted(f for r in roots if r.exists() for f in r.rglob("*.jsonl")):
        st = db.get_state(con, "claude_usage", str(f))
        size = f.stat().st_size
        off = st["offset"] if st and st["offset"] is not None and st["offset"] <= size else 0
        if off == size:
            continue
        session = _session_of(f)
        with db.tx(con), f.open("rb") as fh:
            fh.seek(off)
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break
                off += len(raw)
                if b'"usage"' not in raw:
                    continue
                try:
                    e = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                ts = to_utc(e.get("timestamp"))
                if e.get("type") == "assistant" and ts and ts >= since:
                    n += _usage(con, e, session, ts)
            db.set_state(con, "claude_usage", str(f), offset=off)
    return n


def _usage(con, e: dict, session: str, ts: str) -> int:
    """Token usage of one model message. A message is repeated once per content block, and a resumed or forked
    session repeats earlier messages: the message id collapses all of them (counted once). Subagent transcripts carry
    their own messages; they are stored with agent_file and never added to the parent session's rows."""
    m = e.get("message") or {}
    u = m.get("usage")
    mid = m.get("id")
    if not mid or not isinstance(u, dict):
        return 0
    parent, _, agent = session.partition("/")
    cur = con.execute("INSERT OR IGNORE INTO claude_usage (message_id, session_id, agent_file, model, ts, input_tokens, "
                "output_tokens, cache_read_tokens, cache_creation_tokens, attribution_skill, source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (mid, parent, agent or None, m.get("model"), ts, u.get("input_tokens"), u.get("output_tokens"),
                 u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens"), e.get("attributionSkill"),
                 "claude_transcript"))
    return cur.rowcount


def collect_hooks(con) -> int:
    """Hook log = session lifecycle audit (SessionStart/End, UserPromptSubmit, Stop). Intervals come from the
    transcripts (complete, same ids), so nothing here creates time intervals; it only records sessions."""
    if not HOOK_LOG.exists():
        return 0
    from .pipeline import read_new_lines
    n = 0
    with db.tx(con):
        for h in read_new_lines(con, "claude_hooks", HOOK_LOG):
            if h.get("event") == "SessionStart":
                db.upsert_activity(con, f"session:{h.get('session_id')}:{h['ts']}", category="session",
                                   label=h.get("source") or "session", session_id=h.get("session_id"),
                                   started_at=h["ts"], basis="actual", source="claude_hooks")
            elif h.get("event") == "SessionEnd":
                row = con.execute("SELECT natural_key, started_at FROM activity WHERE category='session' AND "
                                  "session_id=? AND finished_at IS NULL ORDER BY started_at DESC LIMIT 1",
                                  (h.get("session_id"),)).fetchone()
                if row:
                    con.execute("UPDATE activity SET finished_at=?, duration_s=? WHERE natural_key=?",
                                (h["ts"], _secs(row["started_at"], h["ts"]), row["natural_key"]))
            n += 1
    return n


def hook_main(payload: dict[str, Any]) -> None:
    """Called by Claude Code hooks (stdin JSON). Must be fast and must never fail the session."""
    import os
    import subprocess
    import time
    from datetime import timezone
    try:
        ANALYTICS.mkdir(parents=True, exist_ok=True)
        ev = payload.get("hook_event_name")
        rec = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "event": ev,
               "session_id": payload.get("session_id"), "tool_name": payload.get("tool_name"),
               "tool_use_id": payload.get("tool_use_id")}
        rec["source"] = payload.get("source") or payload.get("reason")
        with HOOK_LOG.open("a") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
        if ev in ("Stop", "SessionEnd"):
            # background sync: detached, low priority, at most once per 60 s
            stamp = ANALYTICS / ".last_sync"
            if not stamp.exists() or time.time() - stamp.stat().st_mtime > 60:
                stamp.touch()
                subprocess.Popen(["nice", "-n", "10", str(REPO_ROOT / ".venv" / "bin" / "python"), "-m",
                                  "lib.prod_analytics", "sync", "--quiet"], cwd=REPO_ROOT,
                                 stdout=subprocess.DEVNULL, stderr=open(ANALYTICS / "sync.log", "a"),
                                 start_new_session=True, env={**os.environ})
    except Exception:
        pass
