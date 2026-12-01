"""Dashboard server: JSON API + the built React app (lib/prod_analytics/web/dist), 127.0.0.1 only.

The front end is built once with Vite (`npm run build` in lib/prod_analytics/web); `serve` rebuilds automatically
when the sources are newer than dist. Node is needed only for building, not for running.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from . import api, db
from .sources.pipeline import SERIES_ROOT

WEB = Path(__file__).resolve().parent / "web"
DIST = WEB / "dist"


def ensure_built() -> None:
    srcs = [p for p in list((WEB / "src").rglob("*")) + [WEB / "index.html", WEB / "package.json", WEB / "vite.config.ts"]
            if p.is_file()]
    newest = max((p.stat().st_mtime for p in srcs), default=0)
    idx = DIST / "index.html"
    if idx.exists() and idx.stat().st_mtime >= newest:
        return
    if not (WEB / "node_modules").exists():
        subprocess.run(["npm", "ci" if (WEB / "package-lock.json").exists() else "install"], cwd=WEB, check=True)
    subprocess.run(["npm", "run", "build"], cwd=WEB, check=True)


def make_app():
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles

    from . import series_root
    cfg = series_root.CONFIG
    app = FastAPI(title=f"{cfg.title if cfg else 'Production'} analytics", docs_url=None, redoc_url=None)
    root = SERIES_ROOT.resolve()
    cache = SERIES_ROOT / "analytics" / ".cache"

    def J(obj):
        if obj is None:
            raise HTTPException(404)
        return JSONResponse(json.loads(json.dumps(obj, default=str)))

    @app.get("/api/meta")
    def _meta():
        return J(api.meta(db.connect()))

    @app.get("/api/overview")
    def _overview():
        return J(api.overview(db.connect()))

    @app.get("/api/season/{n}")
    def _season(n: int):
        return J(api.season(db.connect(), n))

    @app.get("/api/unit/{code}")
    def _unit(code: str):
        return J(api.unit(db.connect(), code))

    @app.get("/api/unit/{code}/shot/{shot}")
    def _shot(code: str, shot: str):
        return J(api.shot(db.connect(), code, shot))

    @app.get("/api/attempts")
    def _attempts(limit: int = 2000):
        return J(api.attempts(db.connect(), limit))

    @app.get("/api/budgets")
    def _budgets():
        return J(api.budgets_view(db.connect()))

    @app.get("/api/optimization")
    def _optimization(units: str | None = None):
        return J(api.optimization(db.connect(), units.split(",") if units else None))

    @app.post("/api/report")
    def _make_report(units: str):
        from . import optimize
        p = optimize.write_report(db.connect(), units.split(","), None)
        return J({"path": str(p)})

    @app.get("/api/report/{rid}")
    def _report(rid: int):
        r = db.connect().execute("SELECT * FROM analysis_report WHERE id=?", (rid,)).fetchone()
        if not r:
            raise HTTPException(404)
        return J({**{k: r[k] for k in r.keys() if k != "metrics_json"}, "markdown": Path(r["path"]).read_text(encoding="utf-8")})

    @app.get("/api/fcc")
    def _fcc_all(project: int | None = None):
        return J(api.fcc_all(db.connect(), project))

    @app.get("/api/fcc/retrospective")
    def _fcc_retro(project: int | None = None):
        return J(api.fcc_retro(db.connect(), project))

    @app.get("/api/fcc/{view}")
    def _fcc(view: str, project: int | None = None):
        return J(api.fcc(db.connect(), view, project))

    @app.post("/api/sync")
    def _sync():
        from . import sync
        return J(sync.run())

    def _safe(path: str) -> Path:
        p = Path(path).resolve()
        if root not in p.parents or not p.is_file():
            raise HTTPException(404)
        return p

    def _proxy(p: Path, kind: str) -> Path:
        cache.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha1(f"{p}:{p.stat().st_mtime_ns}".encode()).hexdigest()[:16]
        out = cache / (f"{h}.mp4" if kind == "video" else f"{h}.jpg")
        if not out.exists():
            tmp = out.with_suffix(".tmp" + out.suffix)
            cmd = (["ffmpeg", "-v", "error", "-y", "-i", str(p), "-vf", "scale=-2:360", "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(tmp)]
                   if kind == "video" else
                   ["ffmpeg", "-v", "error", "-y", "-ss", "1", "-i", str(p), "-frames:v", "1", "-vf", "scale=-2:270", str(tmp)])
            subprocess.run(cmd, check=True, timeout=300)
            tmp.rename(out)
        return out

    @app.get("/preview")
    def preview(path: str):
        p = _safe(path)
        return FileResponse(p if p.suffix == ".mp4" else _proxy(p, "video"), media_type="video/mp4")

    @app.get("/poster")
    def poster(path: str):
        p = _safe(path)
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
            return FileResponse(p)
        return FileResponse(_proxy(p, "poster"), media_type="image/jpeg")

    @app.get("/media")
    def media(path: str):
        return FileResponse(_safe(path))

    if DIST.exists():
        app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

        @app.get("/{full_path:path}")
        def spa(full_path: str):  # client-side routes
            return FileResponse(DIST / "index.html")
    return app


def serve(port: int | None = None, host: str | None = None) -> None:
    """Host/port default to production_settings.yaml analytics.dashboard_host / dashboard_port."""
    import uvicorn
    from lib import production_settings
    host, port = production_settings.dashboard_address(host, port)
    ensure_built()
    uvicorn.run(make_app(), host=host, port=port, log_level="warning")
