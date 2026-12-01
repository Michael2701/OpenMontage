"""Analytics tests run against a neutral synthetic project (tests/lib/neutral_adapter.py), never a real series."""
from __future__ import annotations

import pytest

from lib.prod_analytics import adapter
from tests.lib import neutral_adapter


@pytest.fixture(autouse=True)
def _neutral_adapter():
    adapter.use(neutral_adapter)
    yield
    adapter.use(None)
