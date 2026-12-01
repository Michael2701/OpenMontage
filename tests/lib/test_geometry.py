"""qc geometry on synthetic images: same geometry passes, moved geometry fails, masked regions are ignored."""
from __future__ import annotations

import cv2
import numpy as np
import pytest

from lib.prod_analytics.geometry import GeometryCheck, GeometryThresholds

T = GeometryThresholds(radius_px=4, min_matched=0.5, max_median_px=3.0)


def _frame(path, boxes):
    img = np.full((200, 300, 3), 200, np.uint8)
    for x0, y0, x1, y1 in boxes:
        cv2.rectangle(img, (x0, y0), (x1, y1), (40, 40, 40), -1)
    cv2.imwrite(str(path), img)
    return str(path)


def _edges(path, boxes):
    img = np.full((200, 300), 255, np.uint8)
    for x0, y0, x1, y1 in boxes:
        cv2.rectangle(img, (x0, y0), (x1, y1), 0, 1)
    cv2.imwrite(str(path), img)
    return str(path)


@pytest.fixture()
def ref(tmp_path):
    return _edges(tmp_path / "ref.png", [(50, 50, 150, 150)])


def test_same_geometry_passes_and_overlay_is_written(tmp_path, ref):
    out = tmp_path / "ov.png"
    r = GeometryCheck(T).run(_frame(tmp_path / "f.png", [(50, 50, 150, 150)]), ref, overlay=str(out))
    assert r.passed and r.matched > 0.9 and out.is_file()


def test_moved_geometry_fails(tmp_path, ref):
    r = GeometryCheck(T).run(_frame(tmp_path / "f.png", [(110, 70, 210, 170)]), ref)
    assert not r.passed and r.matched < 0.5


def test_masked_region_is_ignored(tmp_path):
    ref = _edges(tmp_path / "ref.png", [(50, 50, 150, 150), (180, 20, 290, 190)])  # second box = a person
    frame = _frame(tmp_path / "f.png", [(50, 50, 150, 150)])                       # the person stands elsewhere
    assert not GeometryCheck(T).run(frame, ref).passed
    mask = np.zeros((200, 300), np.uint8); mask[10:200, 170:300] = 255
    cv2.imwrite(str(tmp_path / "m.png"), mask)
    assert GeometryCheck(T).run(frame, ref, mask=str(tmp_path / "m.png")).passed
