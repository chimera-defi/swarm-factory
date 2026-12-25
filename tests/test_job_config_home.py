"""Keyed host jobs must not load the host opencode.json's instruction files; the rest of ~/.config stays reachable.
Run: python3 -m pytest tests/test_job_config_home.py -q"""
import json
import pathlib

from conftest import REPO  # noqa: F401  (puts src on the path)
from swarm.core import paths


def test_mirror_keeps_tools_and_drops_host_instructions(tmp_path, monkeypatch):
    real = tmp_path / "config"
    (real / "git").mkdir(parents=True)
    (real / "git" / "ignore").write_text("*.tmp\n")
    (real / "opencode").mkdir()
    (real / "opencode" / "opencode.json").write_text(json.dumps({"instructions": ["/host/rules.md"]}))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(real))
    monkeypatch.setattr(paths, "ROOT", tmp_path / "root")
    paths.job_config_home()
    home = pathlib.Path(paths.job_config_home())   # every job calls it
    assert "instructions" not in json.loads((home / "opencode" / "opencode.json").read_text())
    assert (home / "git" / "ignore").read_text() == "*.tmp\n"
    assert not (home / "opencode").is_symlink()
