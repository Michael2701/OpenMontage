"""OM-3: content-addressed asset registry records."""
from pathlib import Path

import pytest

from lib.asset_registry import AssetRegistry, OwnerApproval, RegistryError, file_sha256

OWNER = OwnerApproval("owner", "yes, approved")


def reg_with(tmp_path, data=b"frame-v1", status="REVIEW"):
    f = tmp_path / "f.png"
    f.write_bytes(data)
    reg = AssetRegistry(tmp_path / "registry.json", 1)
    with reg.transaction():
        reg.register("s01-frame-anna-start-v01", category="frame", character_or_location="anna",
                     description="start", file_path=str(f))
        if status != "DRAFT":
            reg.set_status("s01-frame-anna-start-v01", "REVIEW")
    return reg, f


def test_register_records_sha256(tmp_path):
    reg, f = reg_with(tmp_path)
    assert reg.get("s01-frame-anna-start-v01")["sha256"] == file_sha256(f)


def test_approval_binds_to_bytes_and_overwrite_is_stale(tmp_path):
    reg, f = reg_with(tmp_path)
    with reg.transaction():
        reg.set_status("s01-frame-anna-start-v01", "APPROVED", owner_approval=OWNER)
    assert reg.verify("s01-frame-anna-start-v01")["check"] == "OK"
    f.write_bytes(b"silently repainted")
    v = reg.verify("s01-frame-anna-start-v01")
    assert v["check"] == "STALE" and v["expected"] != v["current"]


def test_cannot_approve_bytes_that_changed_after_review(tmp_path):
    reg, f = reg_with(tmp_path)
    f.write_bytes(b"other")
    with pytest.raises(RegistryError, match="changed after it was registered"):
        with reg.transaction():
            reg.set_status("s01-frame-anna-start-v01", "APPROVED", owner_approval=OWNER)


def test_cannot_lock_changed_approved_bytes(tmp_path):
    reg, f = reg_with(tmp_path)
    with reg.transaction():
        reg.set_status("s01-frame-anna-start-v01", "APPROVED", owner_approval=OWNER)
    f.write_bytes(b"other")
    with pytest.raises(RegistryError, match="changed after approval"):
        with reg.transaction():
            reg.set_status("s01-frame-anna-start-v01", "LOCKED", owner_approval=OWNER)


def test_hash_fields_cannot_be_set_directly(tmp_path):
    reg, f = reg_with(tmp_path)
    with pytest.raises(RegistryError):
        with reg.transaction():
            reg.update("s01-frame-anna-start-v01", sha256="0" * 64)


def test_legacy_records_backfill_and_cli(tmp_path, capsys):
    import json
    from lib.asset_registry import main
    reg, f = reg_with(tmp_path)
    with reg.transaction():
        reg.get("s01-frame-anna-start-v01").pop("sha256")
    assert reg.verify("s01-frame-anna-start-v01")["check"] == "UNHASHED"
    assert main(["backfill", str(tmp_path / "registry.json"), "--season", "1"]) == 0
    assert main(["verify", str(tmp_path / "registry.json"), "--season", "1", "--json"]) == 0
    out = capsys.readouterr().out
    assert '"OK": 1' in out
