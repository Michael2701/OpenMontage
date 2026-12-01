"""Test support: a synthetic controlled project with signed delegations and a control store, wired as the active series."""
from __future__ import annotations

from pathlib import Path

import pytest

from lib.prod_analytics import series_root
from tests.lib.production_control.fakes import Project


def signed_series(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, budgets: list[dict] | None = None,
                  units: list[str] | None = None, rid: str = "del-1", **kw) -> Project:
    """A controlled project (test owner key + test anchor) with one signed delegation, active as the analytics series."""
    proj = Project(tmp_path / "film", tmp_path / "keys", monkeypatch)
    data = {"scope": {"units": units or ["u01_p01/*"]}}
    data["budgets" if budgets else "budget"] = budgets or {"unit": "kling_credits", "limit": 100}
    proj.delegate(rid, **data, **kw)
    monkeypatch.setattr(series_root, "CONFIG", series_root.SeriesConfig(series_dir=proj.root, title="Film", code="film"))
    monkeypatch.setattr(series_root, "CONFIG_ERROR", None)
    monkeypatch.setenv("OM_ANALYTICS_DB", str(tmp_path / "analytics" / "production.db"))
    return proj


def reserve(proj: Project, authority: str, amount: float, *, resource: str = "kling_credits",
            operation: str = "generation.video.submit", unit: str = "u01_p01/001.1", state: str = "completed",
            actual: float | None = None, key: str | None = None) -> str:
    """One reservation in the project's production-control store, settled to ``state``."""
    from lib.production_control.store import Store
    st = Store((proj.root / ".fcc/instrument/control.db"))
    with st.tx() as c:
        op = st.insert(c, project_id="test-film", op_key=key or f"k-{authority}-{amount}-{unit}-{operation}-{state}",
                       authority=authority, unit=unit, operation=operation, tool="t", resource=resource,
                       estimate=amount, attempt=1)
    if state != "reserved":
        st.settle(op, state, actual)
    st.close()
    return op
