"""Record a production operation from any script (append-only, lock-protected, never breaks production).

    from lib.prod_analytics.record import track
    with track("audio_mix", unit="unit-01", output="…/opening_mix.wav") as op:
        run_the_mix()
        op["output_duration_s"] = 40.8          # optional extra facts

or from the shell (wraps any command and measures it):

    python -m lib.prod_analytics run --op audio_mix --unit unit-01 --output X -- python3 mix_opening.py

Writes one JSON line to <series>/analytics/ops.jsonl (series_root.py); `sync` ingests it idempotently (key).
Paid operations must record their charges: charges=[{"resource": "usd", "amount": 0.2, "basis": "actual"}].
"""
from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from lib.paths import PROJECTS_DIR



def ops_log() -> Path:
    """OM_ANALYTICS_OPS, else <active series>/analytics/<analytics.ops_log_filename>."""
    from lib import production_settings
    from . import series_root
    override = series_root.getenv("OM_ANALYTICS_OPS", "LEGACY_ANALYTICS_OPS")
    if override:
        return Path(override)
    return series_root.require().analytics_dir / production_settings.get("analytics.ops_log_filename")


def _utc(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_op(**op: Any) -> str | None:
    """Append one operation record. Returns its key, or None if the write failed (never raises)."""
    try:
        op.setdefault("key", uuid.uuid4().hex)
        op.setdefault("recorded_at", _utc())
        log = ops_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(op, default=str, ensure_ascii=False) + "\n"
        with log.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(line)
            fh.flush()
            fcntl.flock(fh, fcntl.LOCK_UN)
        return op["key"]
    except Exception:
        return None


@contextmanager
def track(op_type: str, *, provider: str = "local", category: str = "local_compute", **fields: Any) -> Iterator[dict]:
    """Measure a block. Exceptions are recorded as FAILED (technical) and re-raised."""
    op: dict[str, Any] = {"op_type": op_type, "provider": provider, "category": category, **fields}
    t0, wall0 = time.monotonic(), time.time()
    op["started_at"] = _utc(wall0)
    try:
        yield op
        op.setdefault("status", "COMPLETED")
    except BaseException as exc:
        op["status"], op["failure_kind"], op["error"] = "FAILED", "technical", f"{type(exc).__name__}: {exc}"[:300]
        raise
    finally:
        op["duration_s"] = round(time.monotonic() - t0, 3)
        op["finished_at"] = _utc(wall0 + op["duration_s"])
        record_op(**op)
