"""Fixtures for production-control tests (helpers live in fakes.py so tests and fixtures share one module)."""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.lib.production_control.fakes import CALLS, FakePaidVideo, Project


@pytest.fixture
def proj(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    CALLS.clear()
    # never write measurement records into a real series' analytics from tests
    monkeypatch.setenv("OM_ANALYTICS_OPS", str(tmp_path / "analytics/ops.jsonl"))
    monkeypatch.setenv("OM_ANALYTICS_DB", str(tmp_path / "analytics/production.db"))
    FakePaidVideo.mode = "ok"
    FakePaidVideo.actual = None
    return Project(tmp_path / "film", tmp_path / "keys", monkeypatch)


@pytest.fixture(autouse=True)
def _reset_fakes():
    FakePaidVideo.mode = "ok"
    FakePaidVideo.actual = None
    yield
    FakePaidVideo.mode = "ok"
    FakePaidVideo.actual = None
