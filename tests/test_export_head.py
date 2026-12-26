"""The current HEAD exports cleanly, so a land that would break the public export fails before it lands."""
import os
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("git") is None or shutil.which("gitleaks") is None,
                    reason="export.sh needs git and gitleaks")
def test_export_head_is_clean(tmp_path):
    out = tmp_path / "out"
    host = pathlib.Path.home() / ".config" / "crss" / "routing.json"
    routing = host if host.is_file() else REPO / "examples" / "routing.example.json"
    env = {**os.environ, "SWARM_EXPORT_REF": "HEAD", "SWARM_EXPORT_REPO": str(REPO),
           "SWARM_ROUTING": str(routing)}
    r = subprocess.run(["bash", str(REPO / "export.sh"), str(out)], cwd=REPO, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
