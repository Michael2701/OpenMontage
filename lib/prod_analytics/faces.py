"""Face detection + character identification for QC (who is in a frame, and is it really that character).

Models (commercial-safe, outside the repo): OpenCV Zoo YuNet face detector (MIT) and SFace recognizer (Apache-2.0)
in the folder set by production_settings.yaml faces.opencv_zoo. (The insightface buffalo_l models in LatentSync are non-commercial research only: not used.)

Gallery: every approved view of every character in <series>/characters/<name>/*.png (or flat <name>_*.png), cached by
file hash in analytics/face_gallery.npz.

Calibration (a project's own opening, 2 views per character at minimum):
- references, leave-one-out: 76/78 faces identified as the right character (the misses: a character with one view, and
  a full-body view whose face is tiny). Median margin over the next character 0.30.
- generated frames: true matches 0.43-0.67 with margin >= 0.12; an invented face scored 0.32-0.41 against wrong
  characters with margin ~ 0.
Hence the defaults: MATCH = own similarity >= 0.40 and best by >= 0.10; MISMATCH = face big enough but own < 0.35 or
another character wins by >= 0.05; otherwise UNSURE. Faces under 80 px high are not judged (TOO_SMALL). A project
overrides them in series.json production_analytics.faces.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from lib import production_settings  # noqa: E402
ZOO = production_settings.path("faces.opencv_zoo")  # production_settings.yaml faces.opencv_zoo / env OPENCV_ZOO
DET = ZOO / "face_detection_yunet_face_detection_yunet_2023mar.onnx"
REC = ZOO / "face_recognition_sface_face_recognition_sface_2021dec.onnx"
from . import series_root  # noqa: E402
from .series_root import ANALYTICS_DIR, CHAR_DIR, SERIES_ROOT  # noqa: E402
CACHE = ANALYTICS_DIR / "face_gallery.npz"

# Defaults; a project overrides them in series.json production_analytics.faces
# ({"match_sim", "match_margin", "mismatch_sim", "mismatch_margin", "min_face_px"}).
_T = series_root.CONFIG.faces if series_root.CONFIG else {}
MATCH_SIM, MATCH_MARGIN = float(_T.get("match_sim", 0.40)), float(_T.get("match_margin", 0.10))
MISMATCH_SIM, MISMATCH_MARGIN = float(_T.get("mismatch_sim", 0.35)), float(_T.get("mismatch_margin", 0.05))
MIN_FACE_PX = int(_T.get("min_face_px", 80))

_det = _rec = None


def _models():
    global _det, _rec
    if _det is None:
        import cv2
        if not DET.exists() or not REC.exists():
            raise FileNotFoundError(f"face models missing in {ZOO} (YuNet 2023mar + SFace 2021dec from opencv_zoo)")
        _det = cv2.FaceDetectorYN.create(str(DET), "", (320, 320), 0.6)
        _rec = cv2.FaceRecognizerSF.create(str(REC), "")
    return _det, _rec


@dataclass
class Face:
    box: tuple[float, float, float, float]   # x, y, w, h in source pixels
    score: float
    emb: np.ndarray


def detect(img: np.ndarray, scales: tuple[int, ...] = (640, 1024, 1600, 2400)) -> list[Face]:
    """All faces, de-duplicated across scales (small faces need the large scale, big close-ups the small one)."""
    import cv2
    det, rec = _models()
    out: list[Face] = []
    h, w = img.shape[:2]
    for L in scales:
        s = min(1.0, L / max(h, w))
        im = cv2.resize(img, (int(w * s), int(h * s))) if s < 1 else img
        det.setInputSize((im.shape[1], im.shape[0]))
        _, f = det.detect(im)
        for r in (f if f is not None else []):
            e = rec.feature(rec.alignCrop(im, r)).flatten()
            e = e / np.linalg.norm(e)
            box = tuple(float(v) / s for v in r[:4])
            if not any(abs(box[0] - o.box[0]) < 0.3 * max(box[2], 8) and abs(box[1] - o.box[1]) < 0.3 * max(box[3], 8)
                       for o in out):
                out.append(Face(box, float(r[14]), e))
        if s >= 1:
            break
    return out


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


def gallery(char_dir: Path = CHAR_DIR, cache: Path | None = CACHE) -> dict[str, np.ndarray]:
    """{character: (n, 128) embeddings} from every approved view with a detectable face."""
    import cv2
    old = {}
    if cache and cache.exists():
        z = np.load(cache, allow_pickle=True)
        old = z["items"].item()
    items, out = {}, {}
    for p in sorted(char_dir.glob("*.png")) or sorted(char_dir.glob("*/*.png")):  # flat (old) or characters/<name>/
        name = p.name.split("_master")[0].split("_closeup")[0].split("_expr")[0].split("_fullbody")[0]
        key = f"{p.name}:{_sha(p)}"
        if key in old:
            items[key] = old[key]
        else:
            fs = detect(cv2.imread(str(p)))
            items[key] = (name, max(fs, key=lambda f: f.box[2] * f.box[3]).emb if fs else None)
    for name, e in items.values():
        if e is not None:
            out.setdefault(name, []).append(e)
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        np.savez(cache, items=np.array(items, dtype=object))
    return {k: np.stack(v) for k, v in out.items()}


def scores(face: Face, gal: dict[str, np.ndarray]) -> dict[str, float]:
    return {c: float((g @ face.emb).max()) for c, g in gal.items()}


@dataclass
class Verdict:
    character: str
    status: str            # MATCH | MISMATCH | UNSURE | TOO_SMALL | ABSENT
    similarity: float | None = None
    best_other: tuple[str, float] | None = None
    face_px: int | None = None


def check_frame(expected: list[str], faces: list[Face], gal: dict[str, np.ndarray]) -> dict:
    """Who must be visible vs who is. Faces that confidently match a character are assigned to that character first;
    each expected character without such a face is judged on the most similar remaining face.
    Returns {"verdicts": [Verdict], "extra": [(character, sim)] confident faces of characters not expected,
    "unknown_faces": n faces matching nobody}."""
    conf: dict[int, tuple[str, float]] = {}
    for i, f in enumerate(faces):
        sc = sorted(scores(f, gal).items(), key=lambda x: -x[1])
        if not sc:
            continue
        runner_up = sc[1][1] if len(sc) > 1 else 0.0     # a one-character gallery: no rival, the margin is the similarity
        if f.box[3] >= MIN_FACE_PX and sc[0][1] >= MATCH_SIM and sc[0][1] - runner_up >= MATCH_MARGIN:
            conf[i] = sc[0]
    verdicts, used = [], set()
    for ch in expected:
        hit = [(i, v) for i, (c, v) in conf.items() if c == ch and i not in used]
        if hit:
            i, v = max(hit, key=lambda x: x[1])
            used.add(i)
            sc = scores(faces[i], gal)
            other = max(((c, x) for c, x in sc.items() if c != ch), key=lambda x: x[1], default=None)
            verdicts.append(Verdict(ch, "MATCH", round(v, 3), (other[0], round(other[1], 3)) if other else None,
                                    int(faces[i].box[3])))
            continue
        rest = [i for i in range(len(faces)) if i not in conf and i not in used]
        if ch not in gal:
            verdicts.append(Verdict(ch, "UNSURE"))
            continue
        if not rest:
            verdicts.append(Verdict(ch, "ABSENT"))
            continue
        i = max(rest, key=lambda k: scores(faces[k], gal)[ch])
        used.add(i)
        verdicts.append(_judge(ch, faces[i], gal))
    extra = [(c, round(v, 3)) for i, (c, v) in conf.items() if i not in used and c not in expected]
    unknown = sum(1 for i in range(len(faces)) if i not in conf and i not in used)
    return {"verdicts": verdicts, "extra": extra, "unknown_faces": unknown}


def _judge(expected: str, f: Face, gal: dict[str, np.ndarray]) -> Verdict:
    sc = scores(f, gal)
    own = sc[expected]
    other = max(((c, v) for c, v in sc.items() if c != expected), key=lambda x: x[1])
    px = int(f.box[3])
    if px < MIN_FACE_PX:
        return Verdict(expected, "TOO_SMALL", round(own, 3), (other[0], round(other[1], 3)), px)
    if own >= MATCH_SIM and own - other[1] >= MATCH_MARGIN:
        st = "MATCH"
    elif own < MISMATCH_SIM or other[1] - own >= MISMATCH_MARGIN:
        st = "MISMATCH"
    else:
        st = "UNSURE"
    return Verdict(expected, st, round(own, 3), (other[0], round(other[1], 3)), px)


# ------------------------------------------------------------------ people (presence regardless of facing)
YOLOX = ZOO / "object_detection_yolox_2022nov.onnx"   # OpenCV Zoo YOLOX-S (Apache-2.0), COCO class 0 = person
_yolo = None


def people(img: np.ndarray, conf: float = 0.35, min_h_frac: float = 0.08) -> list[tuple[float, float, float, float, float]]:
    """Person boxes (x, y, w, h, score) in source pixels; people shorter than min_h_frac of the frame are ignored
    (background specks). Counts characters seen from the back or in profile, which face checks cannot."""
    import cv2
    global _yolo
    if _yolo is None:
        if not YOLOX.exists():
            raise FileNotFoundError(f"{YOLOX} missing (object_detection_yolox_2022nov.onnx from opencv_zoo)")
        net = cv2.dnn.readNet(str(YOLOX))
        grids, strides = [], []
        for st in (8, 16, 32):
            n = 640 // st
            xv, yv = np.meshgrid(np.arange(n), np.arange(n))
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), st))
        _yolo = (net, np.concatenate(grids).astype(np.float32), np.concatenate(strides).astype(np.float32))
    net, grid, stride = _yolo
    h, w = img.shape[:2]
    r = min(640 / h, 640 / w)
    pad = np.full((640, 640, 3), 114.0, np.float32)
    pad[: int(h * r), : int(w * r)] = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2RGB), (int(w * r), int(h * r))).astype(np.float32)
    net.setInput(np.transpose(pad, (2, 0, 1))[None])
    d = net.forward(net.getUnconnectedOutLayersNames())[0][0]
    xy = (d[:, :2] + grid) * stride
    wh = np.exp(d[:, 2:4]) * stride
    score = d[:, 4] * d[:, 5]                                    # objectness × person class
    keep = score >= conf
    boxes = np.concatenate([xy - wh / 2, wh], 1)[keep]
    sc = score[keep]
    idx = cv2.dnn.NMSBoxes(boxes.tolist(), sc.tolist(), conf, 0.5)
    out = []
    for i in np.array(idx).flatten():
        x, y, bw, bh = (boxes[i] / r).tolist()
        if bh >= min_h_frac * h:
            out.append((x, y, bw, bh, float(sc[i])))
    return out
