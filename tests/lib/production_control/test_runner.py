"""tools.run: the structured CLI route passes the same boundary; exit code 3 on refusal."""
import json
import subprocess
import sys
from pathlib import Path

OM = Path(__file__).resolve().parents[3]


def test_runner_refuses_unauthorized_paid_call_and_lists_tools(proj, tmp_path):
    spec = tmp_path / "in.json"
    spec.write_text(json.dumps({"command": "image_to_video", "model": "m", "prompt": "p", "shot_id": "tst-sc01-sh01",
                                "images": [str(proj.root / "frames/sh01.png")], "max_credits_estimate": 5,
                                "output_path": str(proj.root / "media/x.mp4"),
                                "jobs_ledger": str(proj.root / "kling_jobs.json")}))
    import os
    r = subprocess.run([sys.executable, "-m", "tools.run", "kling_cli_video", "--inputs", str(spec),
                        "--unit", "sc01/sh01"], cwd=str(OM), capture_output=True, text=True, env=dict(os.environ),
                       timeout=120)
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert r.returncode == 3 and out["production_control"]["gate"] == "G-CONFIG"
    ls = subprocess.run([sys.executable, "-m", "tools.run", "--list"], cwd=str(OM), capture_output=True, text=True,
                        timeout=300)
    rows = json.loads(ls.stdout)
    assert {"tool": "kling_cli_video", "billing": "paid"}.items() <= next(x for x in rows if x["tool"] == "kling_cli_video").items()
