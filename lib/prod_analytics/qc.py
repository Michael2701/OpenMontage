"""Generic QC gates (they need no project format):

1. continuity_board — a new start/tail frame next to the scene's establishing shot and every accepted shot of the
   same scene, with the location's continuity questions printed on the sheet. Spatial relations (which wall is
   behind whom, how many tables, where the window is) are judged on this board, never on the frame alone.
2. flicker — temporal stability of any post-processed clip inside a region: a processed clip may not add flicker
   compared with its source (still frames hide flicker that is obvious in motion).

    python -m lib.prod_analytics qc board NEW.png REF1 REF2 … --out board.png [--title "new frame"]
    python -m lib.prod_analytics qc flicker SRC.mov OUT.mov X0,Y0,X1,Y1     (exit 2 = more flicker than the source)

Gates that need a project's own scene format (storyboard, clip identity, final cut against a scene pack) belong to
that project; the season-1 versions are in git history.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

QUESTIONS = [
    "Same room? walls, floor, ceiling, light",
    "Window: count, wall, side of frame, frame colour",
    "Furniture: how many tables / stoves, on which wall, in what order",
    "Each character: same seat, same side of the table, facing the same way as in the establishing shot",
    "Props on the table / shelves where they were",
    "Neighbouring shots: does the cut read as the same space?",
]


def _frame(path: str, t: float = 1.0) -> np.ndarray:
    import cv2
    if path.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
        return cv2.imread(path)
    b = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", path, "-frames:v", "1", "-f", "image2pipe",
                        "-vcodec", "png", "-"], capture_output=True).stdout
    return cv2.imdecode(np.frombuffer(b, np.uint8), cv2.IMREAD_COLOR)


def continuity_board(new: str, refs: list[str], out: str, title: str = "") -> str:
    import cv2
    W = 640
    tiles = []
    for i, p in enumerate([new] + refs):
        im = _frame(p)
        if im is None:
            continue
        im = cv2.resize(im, (W, int(im.shape[0] * W / im.shape[1])))
        im = cv2.resize(im, (W, 360))
        label = ("NEW: " if i == 0 else "") + Path(p).stem
        cv2.rectangle(im, (0, 0), (W, 26), (0, 0, 0), -1)
        cv2.putText(im, label[:60], (6, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 255) if i == 0 else (255, 255, 255), 1)
        if i == 0:
            cv2.rectangle(im, (0, 0), (W - 1, 359), (0, 255, 255), 4)
        tiles.append(im)
    cols = 3
    while len(tiles) % cols:
        tiles.append(np.zeros_like(tiles[0]))
    grid = np.vstack([np.hstack(tiles[i:i + cols]) for i in range(0, len(tiles), cols)])
    panel = np.full((40 + 26 * len(QUESTIONS), grid.shape[1], 3), 24, np.uint8)
    cv2.putText(panel, f"CONTINUITY BOARD {title}", (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 255), 2)
    for k, q in enumerate(QUESTIONS):
        cv2.putText(panel, f"[ ] {q}", (14, 60 + 26 * k), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (230, 230, 230), 1)
    cv2.imwrite(out, np.vstack([panel, grid]))
    return out


def _luma_diffs(path: str, roi: tuple[int, int, int, int]) -> np.ndarray:
    w, h = map(int, subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                                    "-of", "csv=p=0", path], capture_output=True, text=True).stdout.strip().split(","))
    d = subprocess.Popen(["ffmpeg", "-v", "error", "-i", path, "-f", "rawvideo", "-pix_fmt", "gray", "-"], stdout=subprocess.PIPE)
    X0, Y0, X1, Y1 = roi
    prev, out = None, []
    while True:
        b = d.stdout.read(w * h)
        if len(b) < w * h:
            break
        f = np.frombuffer(b, np.uint8).reshape(h, w)[Y0:Y1, X0:X1].astype(np.float32)
        if prev is not None:
            out.append(np.abs(f - prev).mean())
        prev = f
    return np.array(out)


def flicker(src: str, processed: str, roi: tuple[int, int, int, int], tolerance: float = 1.05) -> dict:
    a, b = _luma_diffs(src, roi), _luma_diffs(processed, roi)
    res = {"source_mean": round(float(a.mean()), 3), "processed_mean": round(float(b.mean()), 3),
           "source_p95": round(float(np.percentile(a, 95)), 3), "processed_p95": round(float(np.percentile(b, 95)), 3)}
    res["pass"] = res["processed_mean"] <= res["source_mean"] * tolerance and res["processed_p95"] <= res["source_p95"] * tolerance * 1.05
    return res
