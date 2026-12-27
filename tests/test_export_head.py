"""The current HEAD exports cleanly, so a land that would break the public export fails before it lands."""
import os
import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
GATE = bool(os.environ.get("SWARM_REQUIRE_EXPORT_GATE") or os.environ.get("CI"))   # there a missing tool is a failure, not a skip


EXAMPLE = REPO / "examples" / "routing.example.json"


NAMED_AT_START = os.environ.get("SWARM_ROUTING", "")   # read before collection goes on: other modules set it to their own stand-ins


def own_config(named=NAMED_AT_START):
    """The config whose values the export is compared with: the one SWARM_ROUTING named, else this machine's own."""
    if named and not pathlib.Path(named).parent.name.startswith("swarm-test-routing-"):   # conftest's stand-in is nobody's config
        return pathlib.Path(named)
    return pathlib.Path.home() / ".config" / "crss" / "routing.json"


def test_the_config_named_by_swarm_routing_is_the_one_compared(tmp_path):
    assert own_config(str(tmp_path / "routing.json")) == tmp_path / "routing.json"


def test_a_stand_in_that_another_module_sets_later_is_not_compared(tmp_path, monkeypatch):
    before = own_config()
    monkeypatch.setenv("SWARM_ROUTING", str(tmp_path / "routing.json"))
    assert own_config() == before


@pytest.mark.skipif(not GATE and not (shutil.which("gitleaks") and (REPO / ".git").exists()), reason="the export needs gitleaks and a git checkout")
def test_export_head_is_clean(tmp_path):
    out = tmp_path / "out"
    own = own_config()   # with it every private value is compared; without it only the look of things
    private = own.is_file() and own.read_bytes() != EXAMPLE.read_bytes()   # the published example names nothing, so a strict run would refuse it
    env = {**os.environ, "SWARM_EXPORT_REF": "HEAD", "SWARM_EXPORT_REPO": str(REPO), "SWARM_EXPORT_STRICT": "1" if private else "",
           "SWARM_ROUTING": str(own if private else EXAMPLE)}
    r = subprocess.run(["bash", str(REPO / "scripts/export.sh"), str(out)], cwd=REPO, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (out / "README.md").exists() and not list(out.rglob("*.env")) and not (out / "scripts/export.private").exists()
