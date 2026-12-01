"""Reference-asset registry for a series season: ids, status workflow, provenance.

One JSON file per season library (e.g.
``projects/_series/<series>/shared/season_01/registry.json``) is the machine
source of truth; the human-readable ``ASSET_REGISTRY.md`` summarises it.

Status workflow (upper-case, in order)::

    DRAFT -> REVIEW -> APPROVED -> LOCKED
       \\______\\________________-> REJECTED

* The agent may create DRAFT assets and move them to REVIEW or REJECTED.
* APPROVED and LOCKED require ``owner_approval=OwnerApproval(...)`` carrying
  the owner's name and the verbatim words of their approval. The agent must
  only construct one after the owner actually said so.
* A LOCKED asset is immutable; regenerating it needs a new asset id.

Fields are only ever filled with known data: anything unknown stays ``None``.
Never invent seeds, prices or provider metadata.

Contact sheets: :func:`contact_sheet` lays out labelled thumbnails with Pillow.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

STATUSES = ("DRAFT", "REVIEW", "APPROVED", "LOCKED", "REJECTED")
CATEGORIES = ("character", "location", "costume", "prop", "style", "voice",
              "frame",  # frame = start/tail frame of a montage plan (owner approves it before any paid video)
              "clip")   # clip = generated video of a montage plan (owner approves it before the edit)
OWNER_ONLY = {"APPROVED", "LOCKED"}
ALLOWED = {
    "DRAFT": {"REVIEW", "REJECTED"},
    "REVIEW": {"DRAFT", "APPROVED", "REJECTED"},
    "APPROVED": {"LOCKED", "REVIEW"},
    "LOCKED": set(),
    "REJECTED": {"DRAFT"},
}
FIELDS = (
    "asset_id", "season", "category", "character_or_location", "description",
    "status", "source_model", "provider", "model_version", "generation_parameters",
    "seed", "reference_dependencies", "file_path", "generation_cost_usd",
    "created_at", "approved_at", "sha256", "approved_sha256",
)
# Content addressing (OM-3): `sha256` = bytes of file_path when registered (or when file_path changes);
# `approved_sha256` = bytes the owner approved/locked. verify() reports STALE when an approved or locked file no
# longer has those bytes; a path, name or timestamp alone never counts as identity.
_ID_RE = re.compile(r"^s\d{2}-[a-z]+-[a-z0-9_]+-[a-z0-9_]+-v\d{2}$")


class RegistryError(ValueError):
    """Invalid registry operation."""


@dataclass(frozen=True)
class OwnerApproval:
    """Evidence that the project owner approved an asset."""

    approved_by: str
    statement: str  # the owner's own words, verbatim

    def __post_init__(self) -> None:
        if not self.approved_by.strip() or not self.statement.strip():
            raise RegistryError("owner approval needs approved_by and the owner's verbatim statement")


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def make_asset_id(season: int, category: str, subject: str, view: str, version: int = 1) -> str:
    """``s01-character-anna-master_portrait-v01`` style ids."""
    aid = f"s{season:02d}-{category}-{subject}-{view}-v{version:02d}"
    if category not in CATEGORIES or not _ID_RE.match(aid):
        raise RegistryError(f"bad asset id parts: {aid!r}")
    return aid


class AssetRegistry:
    def __init__(self, path: Path | str, season: int):
        self.path = Path(path)
        self.season = season
        self._in_transaction = False
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data.get("season") != season:
                raise RegistryError(f"{self.path} is for season {self.data.get('season')}, not {season}")
        else:
            self.data = {"version": "1.0", "season": season, "assets": {}}

    # -- persistence -------------------------------------------------------
    def reload(self) -> None:
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))

    @contextmanager
    def transaction(self):
        """Exclusive, read-modify-write section. Several processes may share one
        registry file. Every mutation must go through here, or concurrent
        writers silently overwrite each other's changes. Re-entrant: a nested call joins the open transaction (the
        outer one saves). If the body raises, nothing is saved and the in-memory copy is reloaded from the file."""
        if self._in_transaction:
            yield self
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(".lock")
        with open(lock, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                self.reload()
                self._in_transaction = True
                try:
                    yield self
                except BaseException:
                    self.reload()          # drop the half-applied mutations of the aborted body
                    raise
                self._save()
            finally:
                self._in_transaction = False
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _require_transaction(self, what: str) -> None:
        """A mutation outside transaction() would change only this process's copy and silently never reach the
        file; refuse it instead."""
        if not self._in_transaction:
            raise RegistryError(f"{what} outside `with registry.transaction():` would not be saved")

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    @property
    def assets(self) -> dict[str, dict[str, Any]]:
        return self.data["assets"]

    def get(self, asset_id: str) -> dict[str, Any]:
        try:
            return self.assets[asset_id]
        except KeyError:
            raise RegistryError(f"unknown asset {asset_id}") from None

    def find(self, **match: Any) -> list[dict[str, Any]]:
        return [a for a in self.assets.values() if all(a.get(k) == v for k, v in match.items())]

    # -- mutations ---------------------------------------------------------
    def register(self, asset_id: str, *, category: str, character_or_location: str,
                 description: str, file_path: str | None = None, **fields: Any) -> dict[str, Any]:
        """Add a DRAFT asset. Unknown fields stay None. Existing ids are refused."""
        self._require_transaction(f"register {asset_id}")
        if asset_id in self.assets:
            raise RegistryError(f"{asset_id} already registered; bump the version instead")
        if category not in CATEGORIES:
            raise RegistryError(f"category must be one of {CATEGORIES}")
        extra = set(fields) - set(FIELDS) - {"notes", "history"}
        if extra:
            raise RegistryError(f"unknown fields: {sorted(extra)}")
        if file_path and not Path(file_path).is_file():
            raise RegistryError(f"file_path does not exist: {file_path}")
        if "status" in fields or "approved_at" in fields or "approved_sha256" in fields:
            raise RegistryError("status/approved_at/approved_sha256 are set only via set_status")
        if file_path:
            fields["sha256"] = file_sha256(file_path)
        rec = {k: None for k in FIELDS}
        rec.update(fields)
        rec.update(asset_id=asset_id, season=self.season, category=category,
                   character_or_location=character_or_location, description=description,
                   file_path=file_path, status="DRAFT", created_at=fields.get("created_at") or _now())
        rec["history"] = [{"at": _now(), "status": "DRAFT", "by": "agent", "note": "registered"}]
        self.assets[asset_id] = rec
        return rec

    def update(self, asset_id: str, **fields: Any) -> dict[str, Any]:
        self._require_transaction(f"update {asset_id}")
        rec = self.get(asset_id)
        if rec["status"] == "LOCKED":
            raise RegistryError(f"{asset_id} is LOCKED; create a new version")
        if rec["status"] == "APPROVED" and set(fields) - {"notes"}:
            raise RegistryError(f"{asset_id} is APPROVED; only notes may change")
        bad = set(fields) & {"asset_id", "season", "status", "approved_at", "history", "sha256", "approved_sha256"}
        if bad:
            raise RegistryError(f"cannot update {sorted(bad)} directly")
        rec.update(fields)
        if "file_path" in fields:
            fp = fields["file_path"]
            rec["sha256"] = file_sha256(fp) if fp and Path(fp).is_file() else None
        return rec

    def set_status(self, asset_id: str, status: str, *, note: str = "",
                   owner_approval: Optional[OwnerApproval] = None) -> dict[str, Any]:
        self._require_transaction(f"set_status {asset_id}")
        rec = self.get(asset_id)
        status = status.upper()
        if status not in STATUSES:
            raise RegistryError(f"status must be one of {STATUSES}")
        if status not in ALLOWED[rec["status"]]:
            raise RegistryError(f"{asset_id}: {rec['status']} -> {status} not allowed")
        if status in OWNER_ONLY and owner_approval is None:
            raise RegistryError(f"{status} requires the project owner's explicit approval")
        if status in OWNER_ONLY and not (rec.get("file_path") and Path(rec["file_path"]).is_file()):
            raise RegistryError(f"{asset_id}: cannot approve an asset whose file is missing")
        # hash only for owner statuses (approval binds bytes); DRAFT/REVIEW/REJECTED moves stay cheap for large media
        current = file_sha256(rec["file_path"]) if status in OWNER_ONLY and rec.get("file_path") \
            and Path(rec["file_path"]).is_file() else None
        if status in OWNER_ONLY:
            if status == "LOCKED" and rec.get("approved_sha256") and current != rec["approved_sha256"]:
                raise RegistryError(f"{asset_id}: the file changed after approval; it cannot be locked")
            if status == "APPROVED" and rec.get("sha256") and current != rec["sha256"]:
                raise RegistryError(f"{asset_id}: the file changed after it was registered/reviewed; register a new "
                                    "version instead of approving different bytes")
        rec["status"] = status
        entry = {"at": _now(), "status": status, "by": "agent", "note": note}
        if current:
            entry["sha256"] = current
        if owner_approval:
            entry.update(by=owner_approval.approved_by, statement=owner_approval.statement)
            if status == "APPROVED":
                rec["approved_at"] = entry["at"]
        if status in OWNER_ONLY:
            rec["approved_sha256"] = current
            rec.setdefault("sha256", current)
        rec["history"].append(entry)
        return rec

    # -- content verification (OM-3) ------------------------------------------
    def verify(self, asset_id: str) -> dict[str, Any]:
        """{asset_id, status, check, current, expected}. check: OK | STALE (approved/locked bytes changed) |
        CHANGED (draft/review bytes differ from registration) | MISSING | UNHASHED (legacy record)."""
        rec = self.get(asset_id)
        fp = rec.get("file_path")
        exp = rec.get("approved_sha256") if rec["status"] in OWNER_ONLY else rec.get("sha256")
        out = {"asset_id": asset_id, "status": rec["status"], "expected": exp, "current": None}
        if not fp or not Path(fp).is_file():
            out["check"] = "MISSING"
            return out
        out["current"] = file_sha256(fp)
        if not exp:
            out["check"] = "UNHASHED"
        elif out["current"] == exp:
            out["check"] = "OK"
        else:
            out["check"] = "STALE" if rec["status"] in OWNER_ONLY else "CHANGED"
        return out

    def verify_all(self, statuses: Iterable[str] | None = None) -> list[dict[str, Any]]:
        want = set(statuses) if statuses else None
        return [self.verify(a) for a in sorted(self.assets) if want is None or self.assets[a]["status"] in want]

    def backfill_hashes(self) -> list[str]:
        """Migration for legacy records without `sha256`: hash the current bytes and mark the basis as backfilled
        (an approved legacy record's approved bytes are unknown; the backfill records what is there now)."""
        self._require_transaction("backfill_hashes")
        done = []
        for aid, rec in self.assets.items():
            fp = rec.get("file_path")
            if rec.get("sha256") or not fp or not Path(fp).is_file():
                continue
            rec["sha256"] = file_sha256(fp)
            if rec["status"] in OWNER_ONLY and not rec.get("approved_sha256"):
                rec["approved_sha256"] = rec["sha256"]
            rec.setdefault("notes", None)
            rec["history"].append({"at": _now(), "status": rec["status"], "by": "migration",
                                   "note": "sha256 backfilled from current bytes (OM-3 migration)",
                                   "sha256": rec["sha256"]})
            done.append(aid)
        return done

    # -- reporting ---------------------------------------------------------
    def summary(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for a in self.assets.values():
            out.setdefault(a["category"], {}).setdefault(a["status"], 0)
            out[a["category"]][a["status"]] += 1
        return out

    def total_cost(self) -> float:
        return round(sum(a.get("generation_cost_usd") or 0.0 for a in self.assets.values()), 4)


def review_index(reg: AssetRegistry, out_path: Path | str, *, title: str,
                 asset_ids: Iterable[str] | None = None,
                 contact_sheets: Iterable[tuple[str, str]] = ()) -> Path:
    """Markdown review page: contact sheets first, then one row per asset with
    links to the image and its provenance sidecar. Paths are made relative to
    the index so the page works when the folder is opened or moved."""
    out = Path(out_path)
    base = out.parent

    def rel(p: str | None) -> str:
        if not p:
            return "—"
        try:
            return str(Path(p).resolve().relative_to(base.resolve(), walk_up=True))
        except (ValueError, TypeError):
            return str(p)

    ids = list(asset_ids) if asset_ids is not None else sorted(reg.assets)
    lines = [f"# {title}", "", f"Generated {_now()} from `{reg.path.name}`. "
             "Statuses: DRAFT → REVIEW → APPROVED → LOCKED (owner only).", ""]
    for sheet_path, caption in contact_sheets:
        lines += [f"## {caption}", "", f"![{caption}]({rel(sheet_path)})", ""]
    lines += ["## Candidates", "",
              "| # | Asset id | Status | Description | Model | Seed | Refs | Cost | Image | Metadata |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for n, aid in enumerate(ids, 1):
        a = reg.get(aid)
        gp = a.get("generation_parameters") or {}
        cost = a.get("generation_cost_usd")
        lines.append("| {} | `{}` | {} | {} | {} | {} | {} | {} | [img]({}) | [json]({}) |".format(
            n, aid, a["status"], a["description"], a.get("source_model") or "—",
            a.get("seed") if a.get("seed") is not None else "—",
            ", ".join(f"`{r}`" for r in a.get("reference_dependencies") or []) or "—",
            "—" if cost is None else f"${cost:.2f}", rel(a.get("file_path")),
            rel(gp.get("provenance_sidecar"))))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def contact_sheet(items: Iterable[tuple[str, str]], out_path: Path | str, *, title: str = "",
                  columns: int = 3, thumb: int = 512, pad: int = 24) -> Path:
    """Write a labelled grid. *items* are ``(image_path, label)`` pairs."""
    from PIL import Image, ImageDraw, ImageFont

    items = list(items)
    if not items:
        raise RegistryError("contact sheet needs at least one image")
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 22)
        tfont = ImageFont.truetype("DejaVuSans-Bold.ttf", 30)
    except OSError:
        font = tfont = ImageFont.load_default()
    label_h, title_h = 64, (60 if title else 0)
    cols = min(columns, len(items))
    rows = -(-len(items) // cols)
    W = cols * thumb + (cols + 1) * pad
    H = title_h + rows * (thumb + label_h) + (rows + 1) * pad
    sheet = Image.new("RGB", (W, H), (24, 24, 24))
    draw = ImageDraw.Draw(sheet)
    if title:
        draw.text((pad, pad // 2 + 6), title, fill=(240, 240, 240), font=tfont)
    for i, (img_path, label) in enumerate(items):
        r, c = divmod(i, cols)
        x = pad + c * (thumb + pad)
        y = title_h + pad + r * (thumb + label_h + pad)
        with Image.open(img_path) as im:
            im = im.convert("RGB")
            im.thumbnail((thumb, thumb))
            sheet.paste(im, (x + (thumb - im.width) // 2, y + (thumb - im.height) // 2))
        for j, line in enumerate(str(label).split("\n")[:2]):
            draw.text((x, y + thumb + 6 + j * 28), line, fill=(230, 230, 230), font=font)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out)
    return out


def main(argv: list[str] | None = None) -> int:
    """python -m lib.asset_registry verify REGISTRY --season N [--status S ...] [--json]
    python -m lib.asset_registry backfill REGISTRY --season N       (OM-3 migration of legacy records)"""
    import argparse
    import sys

    ap = argparse.ArgumentParser(prog="python -m lib.asset_registry")
    ap.add_argument("action", choices=["verify", "backfill"])
    ap.add_argument("registry")
    ap.add_argument("--season", type=int, required=True)
    ap.add_argument("--status", nargs="*")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    reg = AssetRegistry(a.registry, a.season)
    if a.action == "backfill":
        with reg.transaction():
            done = reg.backfill_hashes()
        print(json.dumps({"backfilled": len(done)}))
        return 0
    rows = reg.verify_all(a.status)
    bad = [r for r in rows if r["check"] in ("STALE", "MISSING", "CHANGED")]
    if a.json:
        print(json.dumps({"checked": len(rows), "problems": bad,
                          "counts": {c: sum(1 for r in rows if r["check"] == c) for c in
                                     ("OK", "STALE", "CHANGED", "MISSING", "UNHASHED")}}, indent=2))
    else:
        for r in bad:
            print(f"{r['check']:<9} {r['asset_id']} ({r['status']})")
        print(f"{len(rows)} checked, {len(bad)} problem(s)")
    return 2 if any(r["check"] == "STALE" for r in bad) else 0


if __name__ == "__main__":
    raise SystemExit(main())
