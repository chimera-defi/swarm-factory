"""The current HEAD exports cleanly, so a land that would break the public export fails before it lands."""
import os
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
GATE = bool(os.environ.get("SWARM_REQUIRE_EXPORT_GATE") or os.environ.get("CI"))   # there a missing tool is a failure, not a skip


@pytest.mark.skipif(not GATE and not (shutil.which("gitleaks") and (REPO / ".git").exists()), reason="the export needs gitleaks and a git checkout")
def test_export_head_is_clean(tmp_path):
    out = tmp_path / "out"
    own = pathlib.Path.home() / ".config" / "crss" / "routing.json"   # with it every private value is compared; without it only the look of things
    env = {**os.environ, "SWARM_EXPORT_REF": "HEAD", "SWARM_EXPORT_REPO": str(REPO), "SWARM_EXPORT_STRICT": "1" if own.is_file() else "",
           "SWARM_ROUTING": str(own if own.is_file() else REPO / "examples" / "routing.example.json")}
    r = subprocess.run(["bash", str(REPO / "scripts/export.sh"), str(out)], cwd=REPO, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (out / "README.md").exists() and not list(out.rglob("*.env")) and not (out / "scripts/export.private").exists()
