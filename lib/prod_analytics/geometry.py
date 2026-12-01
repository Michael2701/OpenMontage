"""Geometry gate: does a generated frame keep the fixed set geometry of its reference?

The reference is an edge map of the intended geometry — e.g. a 3D blockout rendered from the same camera and lens
(black edges on white). For every reference edge pixel we measure the distance to the nearest real edge (Canny) in the
frame; a frame whose room moved has few reference edges matched. This is a tripwire, not a judge: a human still checks
every frame by eye. Thresholds: production_settings.yaml qc.geometry_*.

Validated on an interior set: the right camera matched clearly more edges, closer, than another camera's blockout.

    python -m lib.prod_analytics qc geometry FRAME.png REFERENCE_EDGES.png [--mask IGNORE.png] [--out overlay.png]
    (exit 2 = fails the thresholds)
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class GeometryThresholds:
    radius_px: int
    min_matched: float
    max_median_px: float

    @classmethod
    def from_settings(cls) -> "GeometryThresholds":
        from lib import production_settings as s
        return cls(int(s.get("qc.geometry_radius_px")), float(s.get("qc.geometry_min_matched")),
                   float(s.get("qc.geometry_max_median_px")))


@dataclass(frozen=True)
class GeometryResult:
    frame: str
    reference: str
    edge_px: int
    matched: float
    median_px: float
    passed: bool

    def as_dict(self) -> dict:
        return asdict(self)


class GeometryCheck:
    """Compare a frame against a reference edge map of the same camera and size (the reference is resized to fit)."""

    def __init__(self, thresholds: GeometryThresholds | None = None):
        self.t = thresholds or GeometryThresholds.from_settings()

    @staticmethod
    def _read(path: str, flag: int):
        import cv2
        img = cv2.imread(str(path), flag)
        if img is None:
            raise FileNotFoundError(path)
        return img

    def _reference_edges(self, reference: str, shape: tuple[int, int], mask: str | None) -> np.ndarray:
        import cv2
        h, w = shape
        ref = cv2.resize(self._read(reference, cv2.IMREAD_GRAYSCALE), (w, h), interpolation=cv2.INTER_NEAREST) < 128
        if mask:
            ignore = cv2.resize(self._read(mask, cv2.IMREAD_GRAYSCALE), (w, h), interpolation=cv2.INTER_NEAREST) >= 128
            ref &= ~cv2.dilate(ignore.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
        return ref

    def run(self, frame: str, reference: str, mask: str | None = None, overlay: str | None = None) -> GeometryResult:
        import cv2
        grey = self._read(frame, cv2.IMREAD_GRAYSCALE)
        ref = self._reference_edges(reference, grey.shape, mask)
        edges = cv2.Canny(cv2.GaussianBlur(grey, (5, 5), 0), 40, 120) > 0
        dist = cv2.distanceTransform((~edges).astype(np.uint8), cv2.DIST_L2, 5)[ref]
        matched = float((dist <= self.t.radius_px).mean()) if dist.size else 0.0
        median = float(np.median(dist)) if dist.size else float("inf")
        if overlay:
            self.draw_overlay(frame, ref, overlay)
        return GeometryResult(frame=str(frame), reference=str(reference), edge_px=int(ref.sum()),
                              matched=round(matched, 3), median_px=round(median, 1),
                              passed=matched >= self.t.min_matched and median <= self.t.max_median_px)

    def draw_overlay(self, frame: str, ref_edges: np.ndarray, out: str) -> str:
        """The frame dimmed, reference edges in red: what moved is visible at a glance."""
        import cv2
        img = (self._read(frame, cv2.IMREAD_COLOR).astype(float) * 0.8).astype(np.uint8)
        img[ref_edges] = (0, 0, 255)
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out), img)
        return out
