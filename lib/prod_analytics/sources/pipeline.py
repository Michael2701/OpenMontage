"""Collectors for the production pipeline's own records. All idempotent and restart-safe.

| collector        | source of truth (written by the tools themselves)                              |
|------------------|---------------------------------------------------------------------------------|
| tool_events      | projects/**/events.jsonl  (BaseTool instrumentation: start/finish/duration)      |
| kling            | tool job ledgers: **/kling_jobs.json + the adapter's ledgers() globs              |
| sidecars         | *.png.json provenance (comfyui_qwen_image)                                       |
| registry         | the series' asset registries (series.json production_analytics.registries)        |
| ops              | analytics/ops.jsonl (lib.prod_analytics.record: local ops, wrappers, scripts)    |
| decisions        | analytics/decisions.jsonl (accept / reject / supersede events)                    |
Project-only sources are the adapter's collectors(); legacy readers of an archived season live in git history.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from lib.paths import PROJECTS_DIR, REPO_ROOT

from .. import db
from ..attrib import Attribution, from_kling_shot_id, from_path, image_op_type

from ..series_root import ANALYTICS_DIR, REGISTRY_GLOBS, SERIES_ROOT  # noqa: E402
ANALYTICS = ANALYTICS_DIR
REGISTRIES = list(REGISTRY_GLOBS)


# ------------------------------------------------------------------ helpers

def abspath(p: str | None) -> str | None:
    if not p:
        return None
    q = Path(p)
    if not q.is_absolute():
        q = REPO_ROOT / q
    return str(q.resolve()) if q.exists() else str(q)


def to_utc(ts: str | None, assume_local: bool = False) -> str | None:
    """ISO text in UTC 'Z'. Naive timestamps are local time only when assume_local, else UTC."""
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.astimezone() if assume_local else d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def secs_between(a: str | None, b: str | None) -> float | None:
    if not a or not b:
        return None
    return round((datetime.fromisoformat(b.replace("Z", "+00:00")) -
                  datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds(), 3)


_probe_cache: dict[str, tuple[float | None, str | None]] = {}


def probe(path: str | None) -> tuple[float | None, str | None]:
    """(duration_s, 'WxH') of a media file via ffprobe; (None, None) when unavailable."""
    if not path or not Path(path).exists():
        return None, None
    if path in _probe_cache:
        return _probe_cache[path]
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height:format=duration", "-of", "json", path],
                             capture_output=True, text=True, timeout=30).stdout
        d = json.loads(out or "{}")
        st = (d.get("streams") or [{}])[0]
        dur = float(d.get("format", {}).get("duration")) if d.get("format", {}).get("duration") else None
        res = f"{st['width']}x{st['height']}" if st.get("width") else None
        _probe_cache[path] = (round(dur, 3) if dur else None, res)
    except Exception:
        _probe_cache[path] = (None, None)
    return _probe_cache[path]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def changed(con, source: str, path: Path) -> bool:
    st = db.get_state(con, source, str(path))
    return st is None or st["digest"] != digest(path)


def mark(con, source: str, path: Path) -> None:
    db.set_state(con, source, str(path), digest=digest(path))


def place(con, a: Attribution) -> tuple[int | None, int | None]:
    if not a.unit:
        return None, None
    uid = db.ensure_unit(con, a.unit, a.season)
    sid = db.ensure_shot(con, uid, a.shot) if a.shot else None
    return uid, sid


@contextmanager
def record_guard(con, source: str, path: Path, rec):
    """One record = one SAVEPOINT. A record that fails (CHECK constraint, bad type, …) is rolled back alone, written to
    analytics/notifications.jsonl as 'rejected_record' and skipped; the read offset still advances, so one bad line can
    never block a log (review finding #1)."""
    con.execute("SAVEPOINT rec")
    try:
        yield
        con.execute("RELEASE rec")
    except Exception as exc:
        con.execute("ROLLBACK TO rec")
        con.execute("RELEASE rec")
        notify({"kind": "rejected_record", "source": source, "path": str(path),
                "error": f"{type(exc).__name__}: {exc}"[:300], "record": json.dumps(rec, default=str)[:600]})


def notify(rec: dict) -> None:
    """analytics/notifications.jsonl — the log Claude reads after every sync (every operation ends with a notice)."""
    rec = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **rec}
    try:
        ANALYTICS.mkdir(parents=True, exist_ok=True)
        with (ANALYTICS / "notifications.jsonl").open("a") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def read_new_lines(con, source: str, path: Path) -> Iterator[dict]:
    """Append-only JSONL: yield records after the stored byte offset; offset advances per complete line."""
    st = db.get_state(con, source, str(path))
    off = st["offset"] if st and st["offset"] is not None else 0
    size = path.stat().st_size
    if size < off:  # file was truncated / rotated: start over (upserts are idempotent)
        off = 0
    with path.open("rb") as fh:
        fh.seek(off)
        for raw in fh:
            if not raw.endswith(b"\n"):
                break  # partial line being written; pick it up next time
            off += len(raw)
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                continue
    db.set_state(con, source, str(path), offset=off)


# ------------------------------------------------------------------ tool events (BaseTool instrumentation)

TOOL_MAP = {  # tool -> (provider, op_type, activity category, create attempt?)
    "comfyui_qwen_image": ("comfyui", None, "local_compute", True),
    "kling_cli_video": ("kling", "video", "external_wait", False),   # the attempt comes from the jobs ledger
    "davinci_resolve": ("resolve", "render", "local_compute", True),
    "elevenlabs_voice_design": ("elevenlabs", "speech", "external_wait", True),
    "elevenlabs_tts": ("elevenlabs", "speech", "external_wait", True),
}


def collect_tool_events(con) -> int:
    """Tool events of the active series only. lib.events attributes every path under projects/_series/... to the
    shared projects/_series/events.jsonl, so that file mixes series: keep events whose output lies inside SERIES_ROOT."""
    n = 0
    shared = SERIES_ROOT.parent / "events.jsonl"
    root = SERIES_ROOT.resolve()
    logs = sorted(set(SERIES_ROOT.rglob("events.jsonl")) | ({shared} if shared.exists() else set()))
    for path in logs:
        with db.tx(con):
            for ev in read_new_lines(con, "tool_events", path):
                if not _in_series(con, ev, root):
                    continue
                with record_guard(con, "tool_events", path, ev):
                    n += _tool_event(con, ev)
    return n


def _in_series(con, ev: dict, root: Path) -> bool:
    """An event belongs to the active series if its output lies inside it (resolved like the attribution, against
    the repo root), or — for events without an output (error/finish) — if its call was already recorded here."""
    out = ev.get("output_path")
    if out:
        try:
            return Path(abspath(out)).resolve().is_relative_to(root)
        except OSError:
            return False
    cid = ev.get("call_id")
    key = f"tool:{cid}"   # every recorded start leaves an activity row (attempts only for tools that create them)
    return bool(cid) and con.execute("SELECT 1 FROM activity WHERE natural_key=?", (key,)).fetchone() is not None


def _tool_event(con, ev: dict) -> int:
    cid, tool = ev.get("call_id"), ev.get("tool") or "?"
    if not cid or ev.get("depth"):
        return 0
    provider, op, cat, mk_attempt = TOOL_MAP.get(tool, ("openmontage", "other", "local_compute", True))
    out = abspath(ev.get("output_path"))
    a = from_path(out)
    uid, sid = place(con, a)
    if op is None:  # comfyui stills: frame vs reference (attrib.image_op_type)
        op = image_op_type(out)
    ts = to_utc(ev.get("ts"))
    key = f"tool:{cid}"
    if ev.get("event") == "start":
        if mk_attempt:
            db.upsert_attempt(con, key, provider=provider, op_type=op, unit_id=uid, shot_id=sid, clip=a.clip,
                              started_at=ts, status="RUNNING", output_path=out, source="tool_events",
                              provenance=f"events.jsonl call {cid} ({tool})")
        db.upsert_activity(con, f"tool:{cid}", category=cat, label=tool, unit_id=uid, started_at=ts,
                           basis="actual", source="tool_events")
        return 1
    if ev.get("event") in ("finish", "error"):
        dur = ev.get("duration_s")
        ok = ev.get("event") == "finish" and ev.get("success") is not False
        started = None
        if dur is not None and ts:
            started = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() - dur
            started = datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        att_id = None
        if mk_attempt:
            con.execute("UPDATE attempt SET status='RUNNING', failure_kind=NULL, rejection_reason=NULL WHERE natural_key=? "
                        "AND status='CANCELLED' AND rejection_reason LIKE 'aborted:%'", (key,))  # late finish wins
            att_id = db.upsert_attempt(
                con, key, provider=provider, op_type=op, unit_id=uid, shot_id=sid, clip=a.clip,
                started_at=started, finished_at=ts, duration_s=dur, duration_basis="actual" if dur is not None else "unknown",
                status="COMPLETED" if ok else "FAILED", failure_kind=None if ok else "technical",
                rejection_reason=None if ok else (ev.get("error") or "tool reported failure"),
                output_path=out, source="tool_events", provenance=f"events.jsonl call {cid} ({tool})")
            if ev.get("cost_usd") is not None:
                db.set_charge(con, att_id, "usd", float(ev["cost_usd"]), "actual", note="tool-reported cost_usd")
            if provider in ("comfyui", "resolve") and dur is not None:
                db.set_charge(con, att_id, "gpu_seconds", float(dur), "actual", note="wall clock of the local job")
        db.upsert_activity(con, f"tool:{cid}", category=cat, label=tool, unit_id=uid, attempt_id=att_id,
                           started_at=started or ts, finished_at=ts, duration_s=dur, basis="actual",
                           source="tool_events")
        return 1
    return 0


# ------------------------------------------------------------------ Kling jobs ledger

def _kling_ledgers() -> list[Path]:
    """Tool job ledgers: the generic **/kling_jobs.json plus the adapter's ledgers() globs, inside the series folder."""
    from .. import adapter
    return sorted({p for g in adapter.ledgers() for p in SERIES_ROOT.glob(g) if p.is_file()})


def collect_kling(con) -> int:
    n = 0
    for path in _kling_ledgers():
        if not changed(con, "kling", path):
            continue
        jobs = json.loads(path.read_text()).get("jobs", {})
        with db.tx(con):
            for key, j in jobs.items():
                n += _kling_job(con, key, j, path)
            for j in jobs.values():                 # after all attempts exist: a retry's failure to its predecessor
                _kling_retry(con, j)
            mark(con, "kling", path)
    return n


def _kling_retry(con, j: dict) -> None:
    """A retry record names why the shot's previous attempt failed (code, observation, hypothesis apart): it is
    written on that attempt."""
    r = j.get("retry") or {}
    if not r.get("failure_code") or not str(j.get("attempt", "")).isdigit() or int(j["attempt"]) < 2:
        return
    a = from_kling_shot_id(j.get("shot_id"))
    if not a.unit:
        a = from_path(j.get("output_path"))
    uid, sid = place(con, a)
    prev = con.execute("SELECT natural_key FROM attempt WHERE provider='kling' AND unit_id IS ? AND shot_id IS ? "
                       "AND clip IS ? AND attempt_no=?", (uid, sid, a.clip, int(j["attempt"]) - 1)).fetchone()
    if prev:
        db.upsert_attempt(con, prev[0], failure_code=r["failure_code"], failure_observed=r.get("observed"),
                          failure_hypothesis=r.get("hypothesis"))


def _kling_job(con, key: str, j: dict, path: Path) -> int:
    a = from_kling_shot_id(j.get("shot_id"))
    if not a.unit:
        a = from_path(j.get("output_path"))
    uid, sid = place(con, a)
    gen = j.get("generationId")
    args = j.get("arguments") or {}
    st = (j.get("last_status") or "").upper()
    state = j.get("state") or ""
    if state in ("submit_failed", "failed") or (not gen and state != "submitted"):
        status, fk = "FAILED", "technical"
    elif st in ("COMPLETED", "PARTIAL_COMPLETED") or state == "downloaded":
        status, fk = "COMPLETED", None
    elif st in ("FAILED",):
        status, fk = "FAILED", "technical"
    elif st in ("CANCELLED",):
        status, fk = "CANCELLED", None
    else:
        status, fk = ("RUNNING" if gen else "QUEUED"), None
    image_job = j.get("command") in ("image_to_image", "text_to_image")
    out = j.get("file") or (j.get("files") or [None])[0] or j.get("output_path")
    if not image_job:
        op_type = "video"
    elif out:
        op_type = image_op_type(out)          # the adapter reads the folder (e.g. refs/ vs frames/)
    else:                                     # not downloaded yet: the adapter's reading of the shot id, else by its unit
        op_type = a.op_type or ("frame_image" if a.unit else "reference_image")
    out_dur, out_res = probe(out) if status == "COMPLETED" else (None, None)
    started, finished = to_utc(j.get("submitted_at")), to_utc(j.get("finished_at"))
    nk = f"kling:{gen}" if gen else f"klingjob:{key}"
    att = db.upsert_attempt(
        con, nk, provider="kling", external_id=gen, op_type=op_type, model=j.get("model"),
        unit_id=uid, shot_id=sid, clip=a.clip, attempt_no=int(j["attempt"]) if str(j.get("attempt", "")).isdigit() else None,
        params_json={"command": j.get("command"), "arguments": args, "prompt": j.get("prompt"),
                     "elements": j.get("elements"), "inputs": j.get("inputs")},
        requested_duration_s=float(args["duration"]) if args.get("duration") else None,
        requested_resolution=args.get("resolution"), output_duration_s=out_dur, output_resolution=out_res,
        started_at=started, finished_at=finished, duration_s=secs_between(started, finished),
        duration_basis="actual" if started and finished else "unknown", status=status, failure_kind=fk,
        rejection_reason=(j.get("error") or None) if fk else None, output_path=abspath(out),
        source="kling", provenance=f"{path.relative_to(SERIES_ROOT)} job {key}", historical=0,
        mode=j.get("command"), prompt_sha=(j.get("fingerprint") or {}).get("prompt")
        or (hashlib.sha256(j["prompt"].encode()).hexdigest()[:16] if j.get("prompt") else None),
        prompt_version=j.get("prompt_version") or None, inputs_fingerprint=j.get("fingerprint"),
        changes_json=j.get("changes"))
    cr = j.get("creditsConsumed")
    if cr not in (None, ""):
        db.set_charge(con, att, "kling_credits", float(cr), "actual", note="creditsConsumed from the submit response")
    elif j.get("credits_reconciled") not in (None, ""):
        db.set_charge(con, att, "kling_credits", float(j["credits_reconciled"]), "reconciled",
                      note=j.get("credits_reconciled_note") or "reconciled from the account balance")
    elif j.get("credits_basis") == "price-table" and j.get("credits_charged") not in (None, ""):
        db.set_charge(con, att, "kling_credits", float(j["credits_charged"]), "estimated",
                      note=f"no creditsConsumed from Kling; price table: {j.get('credits_price') or 'kling.prices'}")
    elif gen and j.get("estimate") not in (None, ""):
        db.set_charge(con, att, "kling_credits", float(j["estimate"]), "estimated",
                      note=f"no creditsConsumed in the submit response; pre-submit {j.get('estimate_basis') or 'estimate'} "
                           "used until reconciled with the balance")
    elif status == "FAILED":
        db.set_charge(con, att, "kling_credits", 0.0, "actual", note="submit refused before charge")
    else:
        db.set_charge(con, att, "kling_credits", None, "unknown")
    for i, img in enumerate(j.get("images") or []):
        db.link_input(con, att, abspath(img), "reference" if image_job or i else "start_frame")
    if j.get("tail_image"):
        db.link_input(con, att, abspath(j["tail_image"]), "tail_frame")
    for slot, src in (j.get("inputs") or {}).items():  # named slots: first_image, tail_image, keyframe_N, image_N, audio_N
        role = {"first_image": "start_frame", "tail_image": "tail_frame"}.get(slot) or \
            ("start_frame" if slot == "image_1" and j.get("command") == "omni_ref_video" else None) or \
            ("audio" if slot.startswith("audio") else "source_video" if slot.startswith("video") else "reference")
        if src and not str(src).startswith("http"):
            db.link_input(con, att, abspath(src), role)
    if status == "COMPLETED":
        for f in (j.get("files") or ([out] if out else [])):
            db.ensure_asset(con, abspath(f), "image" if image_job else "video", produced_by=att,
                            duration_s=None if image_job else out_dur, resolution=out_res)
    if started:
        db.upsert_activity(con, f"kling:{gen or key}", category="external_wait", label="kling", unit_id=uid,
                           attempt_id=att, started_at=started, finished_at=finished,
                           duration_s=secs_between(started, finished), basis="actual", source="kling")
    return 1


# ------------------------------------------------------------------ provenance sidecars (Qwen images)

_SKIP_DIRS = {"node_modules", "__pycache__", ".cache"}


def _walk_sidecars(root: Path) -> Iterator[Path]:
    """Every *.png.json under the series folder, without hidden / cache folders."""
    import os
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS)
        for f in sorted(filenames):
            if f.endswith(".png.json"):
                yield Path(dirpath) / f


def collect_sidecars(con) -> int:
    """Provenance sidecars anywhere in the series folder. The same generation copied to another folder (same tool,
    created_at, seed and prompt) is counted once: the first path in sorted order wins."""
    n = 0
    seen: set[tuple] = set()
    for side in _walk_sidecars(SERIES_ROOT):
        try:
            prov = json.loads(side.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(prov, dict) and prov.get("tool") == "comfyui_qwen_image":
            key = (prov.get("created_at"), prov.get("seed"),
                   hashlib.sha256(str(prov.get("prompt")).encode()).hexdigest()[:16])
            if prov.get("created_at") and key in seen:
                if changed(con, "sidecar", side):
                    with db.tx(con):
                        mark(con, "sidecar", side)
                continue
            seen.add(key)
        if not changed(con, "sidecar", side):
            continue
        if not isinstance(prov, dict) or prov.get("tool") != "comfyui_qwen_image":
            with db.tx(con):
                mark(con, "sidecar", side)
            continue
        with db.tx(con):
            n += _sidecar(con, side, prov)
            mark(con, "sidecar", side)
    return n


def _sidecar(con, side: Path, prov: dict) -> int:
    img = str(side)[:-5]
    created = to_utc(prov.get("created_at"))
    params = {k: prov.get(k) for k in ("mode", "seed", "steps", "cfg", "shift", "width", "height", "denoise",
                                        "prompt", "reference_images") if prov.get(k) is not None}
    # match the tool-event attempt that wrote this file (same output path, finished within 15 min of created_at)
    cand = con.execute("SELECT id, finished_at FROM attempt WHERE provider='comfyui' AND source='tool_events' "
                       "AND output_path IN (?, ?)", (img, img.replace(str(REPO_ROOT) + "/", ""))).fetchall()
    if not cand:  # the image + sidecar were moved (references/ → approved/, frames/ → rejected/): same file name
        cand = con.execute("SELECT id, finished_at FROM attempt WHERE provider='comfyui' AND source='tool_events' "
                           "AND output_path LIKE ?", ("%/" + Path(img).name,)).fetchall()
    best = None
    if created:
        c0 = datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
        for r in cand:
            if r["finished_at"]:
                d = abs(datetime.fromisoformat(r["finished_at"].replace("Z", "+00:00")).timestamp() - c0)
                if d < 900 and (best is None or d < best[1]):
                    best = (r["id"], d)
    fields = dict(model=prov.get("model"), model_version=json.dumps(prov.get("model_files")) if prov.get("model_files") else None,
                  params_json=params, requested_resolution=f"{prov.get('width')}x{prov.get('height')}" if prov.get("width") else None)
    if best:
        # the file may have moved since the tool ran: attribution follows its current path (when that path says more)
        a = from_path(img)
        uid, sid = place(con, a) if a.unit else (None, None)
        con.execute("UPDATE attempt SET model=?, model_version=?, params_json=?, requested_resolution=?, output_path=?, "
                    "unit_id=COALESCE(?, unit_id), shot_id=COALESCE(?, shot_id), clip=COALESCE(?, clip) WHERE id=?",
                    (fields["model"], fields["model_version"], json.dumps(params, sort_keys=True, default=str),
                     fields["requested_resolution"], img, uid, sid, a.clip, best[0]))
        att = best[0]
        _merge_duplicate(con, f"sidecar:{img}:{created}", att)
    else:
        a = from_path(img)
        uid, sid = place(con, a)
        timing = prov.get("comfy_timing") or {}
        dur = timing.get("total_s") or timing.get("seconds")
        att = db.upsert_attempt(con, f"sidecar:{img}:{created}", provider="comfyui",
                                op_type=image_op_type(img),
                                unit_id=uid, shot_id=sid, clip=a.clip, finished_at=created, duration_s=dur,
                                duration_basis="actual" if dur else "unknown", status="COMPLETED",
                                output_path=img, source="sidecar", provenance=str(side.relative_to(SERIES_ROOT)),
                                historical=1, **fields)
    db.set_charge(con, att, "usd", float(prov.get("cost_usd") or 0.0), "actual", note="local model, $0 marginal")
    for r in prov.get("reference_images") or []:
        db.link_input(con, att, r, "reference")
    if Path(img).exists():
        db.ensure_asset(con, img, "image", produced_by=att)
    return 1


_RANK = {"QUEUED": 0, "RUNNING": 1, "COMPLETED": 2, "FAILED": 3, "CANCELLED": 3, "SUPERSEDED": 4, "REJECTED": 5, "ACCEPTED": 6}


def _merge_duplicate(con, dup_key: str, keep: int) -> None:
    """A sidecar attempt created before the tool attempt could be matched (review finding #5): move its references and
    any stronger status to the real attempt, then delete it. Idempotent."""
    r = con.execute("SELECT id, status, failure_kind, rejection_reason FROM attempt WHERE natural_key=?", (dup_key,)).fetchone()
    if not r or r["id"] == keep:
        return
    d = r["id"]
    cur = con.execute("SELECT status FROM attempt WHERE id=?", (keep,)).fetchone()[0]
    if _RANK.get(r["status"], 0) > _RANK.get(cur, 0):
        con.execute("UPDATE attempt SET status=?, failure_kind=?, rejection_reason=? WHERE id=?",
                    (r["status"], r["failure_kind"], r["rejection_reason"], keep))
    con.execute("DELETE FROM charge WHERE attempt_id=?", (d,))
    con.execute("INSERT OR IGNORE INTO attempt_input SELECT ?, asset_id, role FROM attempt_input WHERE attempt_id=?", (keep, d))
    con.execute("DELETE FROM attempt_input WHERE attempt_id=?", (d,))
    con.execute("UPDATE asset SET produced_by=? WHERE produced_by=?", (keep, d))
    con.execute("UPDATE activity SET attempt_id=? WHERE attempt_id=?", (keep, d))
    con.execute("UPDATE decision SET attempt_key=(SELECT natural_key FROM attempt WHERE id=?) WHERE attempt_key=?", (keep, dup_key))
    con.execute("DELETE FROM attempt WHERE id=?", (d,))


def dedupe_sidecars(con) -> int:
    """Merge every sidecar-only attempt that duplicates a tool attempt (same file name, finished within 15 s)."""
    n = 0
    with db.tx(con):
        for s in con.execute("SELECT id, natural_key, output_path, finished_at FROM attempt WHERE source='sidecar'").fetchall():
            if not s["output_path"] or not s["finished_at"]:
                continue
            t = con.execute("SELECT id FROM attempt WHERE provider='comfyui' AND source='tool_events' AND output_path LIKE ? "
                            "AND finished_at IS NOT NULL AND ABS(strftime('%s', finished_at) - strftime('%s', ?)) <= 15 "
                            "ORDER BY ABS(strftime('%s', finished_at) - strftime('%s', ?)) LIMIT 1",
                            ("%/" + Path(s["output_path"]).name, s["finished_at"], s["finished_at"])).fetchone()
            if t:
                con.execute("UPDATE attempt SET output_path=? WHERE id=?", (s["output_path"], t["id"]))
                _merge_duplicate(con, s["natural_key"], t["id"])
                n += 1
    return n


# ------------------------------------------------------------------ registry approvals (reference library)

def collect_registry(con) -> int:
    """Owner decisions from the series' asset registries (series.json production_analytics.registries). Applied on
    every sync, not only when a registry changes: an attempt recorded after its file was decided still gets the
    decision (idempotent)."""
    n = 0
    for path in sorted({p for pattern in REGISTRIES for p in SERIES_ROOT.glob(pattern)}):
        assets = json.loads(path.read_text()).get("assets", {})
        with db.tx(con):
            for aid, rec in assets.items():
                fp = rec.get("file_path")
                if not fp:
                    continue
                fp = abspath(fp)
                st = rec.get("status")
                asset = db.ensure_asset(con, fp, "image", registry_id=aid, status=st)
                dec = {"APPROVED": "ACCEPTED", "LOCKED": "ACCEPTED", "REJECTED": "REJECTED"}.get(st)
                if dec:
                    for r in con.execute("SELECT id FROM attempt WHERE output_path=?", (fp,)):
                        db.upsert_attempt(con, con.execute("SELECT natural_key FROM attempt WHERE id=?", (r[0],)).fetchone()[0],
                                          status=dec, failure_kind="quality" if dec == "REJECTED" else None,
                                          rejection_reason="registry: REJECTED" if dec == "REJECTED" else None)
                n += 1
    return n


# ------------------------------------------------------------------ ops log (generic recorder) and decisions

def collect_ops(con) -> int:
    path = ANALYTICS / "ops.jsonl"
    if not path.exists():
        return 0
    n = 0
    with db.tx(con):
        for op in read_new_lines(con, "ops", path):
            with record_guard(con, "ops", path, op):
                a = Attribution(unit=op.get("unit"), shot=op.get("shot"), clip=op.get("clip"), season=op.get("season", 1))
                if not a.unit:
                    a = from_path(op.get("output"))
                uid, sid = place(con, a)
                att = db.upsert_attempt(
                    con, f"op:{op['key']}", provider=op.get("provider") or "local", external_id=op.get("external_id"),
                    op_type=op.get("op_type") or "other", model=op.get("model"), unit_id=uid, shot_id=sid, clip=a.clip,
                    attempt_no=op.get("attempt_no"), params_json=op.get("params"),
                    requested_duration_s=op.get("requested_duration_s"), requested_resolution=op.get("requested_resolution"),
                    output_duration_s=op.get("output_duration_s"), output_resolution=op.get("output_resolution"),
                    started_at=op.get("started_at"), finished_at=op.get("finished_at"), duration_s=op.get("duration_s"),
                    duration_basis="actual" if op.get("duration_s") is not None else "unknown",
                    status=op.get("status") or "COMPLETED", failure_kind=op.get("failure_kind"),
                    rejection_reason=op.get("error"), output_path=abspath(op.get("output")), source="ops",
                    provenance=op.get("note") or "analytics/ops.jsonl")
                for c in op.get("charges") or []:
                    db.set_charge(con, att, c["resource"], c.get("amount"), c.get("basis", "actual"), note=c.get("note"))
                for role, p in (op.get("inputs") or {}).items():
                    for q in (p if isinstance(p, list) else [p]):
                        db.link_input(con, att, abspath(q), role)
                if op.get("output") and op.get("status", "COMPLETED") in ("COMPLETED", "ACCEPTED"):
                    db.ensure_asset(con, abspath(op["output"]), op.get("asset_kind"), produced_by=att)
                if op.get("started_at"):
                    db.upsert_activity(con, f"op:{op['key']}", category=op.get("category") or "local_compute",
                                       label=op.get("op_type"), unit_id=uid, attempt_id=att, started_at=op["started_at"],
                                       finished_at=op.get("finished_at"), duration_s=op.get("duration_s"),
                                       basis="actual", source="ops")
                n += 1
    return n


def collect_decisions(con) -> int:
    """Apply analytics/decisions.jsonl. Selector: natural_key | provider+external_prefix | output_path."""
    path = ANALYTICS / "decisions.jsonl"
    if not path.exists():
        return 0
    n = 0
    with db.tx(con):
        # re-apply all decisions every run (cheap, keeps them winning over re-ingested source facts)
        db.set_state(con, "decisions", str(path), offset=0)
        for d in read_new_lines(con, "decisions", path):
            with record_guard(con, "decisions", path, d):
                if d.get("natural_key"):
                    rows = con.execute("SELECT natural_key FROM attempt WHERE natural_key=?", (d["natural_key"],)).fetchall()
                elif d.get("external_prefix"):
                    rows = con.execute("SELECT natural_key FROM attempt WHERE provider=? AND external_id LIKE ?",
                                       (d.get("provider"), d["external_prefix"] + "%")).fetchall()
                elif d.get("output_path"):
                    rows = con.execute("SELECT natural_key FROM attempt WHERE output_path=?",
                                       (abspath(d["output_path"]),)).fetchall()
                else:
                    rows = []
                for (nk,) in rows:
                    db.upsert_attempt(con, nk, status=d["decision"], failure_kind=d.get("failure_kind"),
                                      rejection_reason=d.get("reason"), failure_code=d.get("failure_code"),
                                      failure_observed=d.get("reason") if d.get("failure_code") else None,
                                      failure_hypothesis=d.get("hypothesis"))
                    con.execute("INSERT OR REPLACE INTO decision (natural_key, attempt_key, decision, failure_kind, "
                                "reason, decided_at, source, failure_code, hypothesis) VALUES (?,?,?,?,?,?,?,?,?)",
                                (d.get("key") or f"{nk}:{d['decision']}", nk, d["decision"], d.get("failure_kind"),
                                 d.get("reason"), d.get("at"), "decisions.jsonl", d.get("failure_code"),
                                 d.get("hypothesis")))
                    n += 1
    return n


def derive_acceptance(con) -> int:
    """Clips in a unit's final cut are accepted, and so is the chain that produced them (lip-sync passes,
    the Kling clip). Only COMPLETED attempts are promoted; explicit decisions are never overridden."""
    n = 0
    with db.tx(con):
        frontier = [r[0] for r in con.execute(
            "SELECT a.produced_by FROM asset_use u JOIN asset a ON a.id=u.asset_id "
            "WHERE u.role='final_clip' AND a.produced_by IS NOT NULL")]
        seen = set()
        while frontier:
            att = frontier.pop()
            if att in seen:
                continue
            seen.add(att)
            con.execute("UPDATE attempt SET status='ACCEPTED', updated_at=? WHERE id=? AND status='COMPLETED'",
                        (db.now(), att))
            n += con.execute("SELECT changes()").fetchone()[0]
            frontier += [r[0] for r in con.execute(
                "SELECT a.produced_by FROM attempt_input i JOIN asset a ON a.id=i.asset_id "
                "WHERE i.attempt_id=? AND i.role IN ('source_video','start_frame','tail_frame') "
                "AND a.produced_by IS NOT NULL", (att,))]
    return n

