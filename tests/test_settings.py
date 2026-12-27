"""Every optional setting has one row: a neutral default, a meaning, and a line in the reference page."""
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

from swarm.core import config, settings

TOP = pathlib.Path(__file__).resolve().parent.parent


def _use(monkeypatch, tmp_path, cfg):
    p = tmp_path / "routing.json"
    p.write_text(json.dumps(cfg))
    monkeypatch.setenv("SWARM_ROUTING", str(p))
    monkeypatch.setattr(config, "PATH", config._INIT_PATH)


def test_defaults_apply_until_the_config_sets_a_value(monkeypatch, tmp_path):
    _use(monkeypatch, tmp_path, {"lanes": {"a": {"bin": "x"}, "b": {}}, "ops": {"apt_reboot": True}, "sandbox": {"ssh": {"admin": "me"}}})
    assert settings.get("ops.apt_reboot") is True and settings.get("ops.apt_upgrade") is False
    assert settings.get("sandbox.ssh.admin") == "me"
    assert (settings.lane("a", "bin"), settings.lane("b", "bin"), settings.lane("gone", "bin")) == ("x", "", "")
    assert settings.lanes_with("bin") == ["a"]
    with pytest.raises(KeyError):
        settings.get("ops.not_listed")


def test_a_wrong_type_is_named(monkeypatch, tmp_path):
    assert settings.problems({"ops": {"apt_reboot": "yes"}, "lanes": {"a": {"spacing_s": "20"}}}) == [
        "ops.apt_reboot: must be true or false (got str)", "lanes.a.spacing_s: must be a number (got str)"]
    assert settings.problems(json.loads((TOP / "examples" / "routing.example.json").read_text())) == []


def test_the_reference_page_holds_the_table():
    page = (TOP / "docs" / "REFERENCE.md").read_text()
    assert settings.reference() in page, "run: swarm config --reference, and paste the table into docs/REFERENCE.md"


def test_the_reference_lists_every_site_and_tuning_key_and_the_example_is_valid():
    example = json.loads((TOP / "examples/routing.example.json").read_text())
    listed = settings.reference()
    assert not [k for k in (*(f"site.{x}" for x in config.SITE_NEUTRAL), *(f"tuning.{x}" for x in config.TUNING_DEFAULTS)) if f"`{k}`" not in listed]
    assert config.validate(example) == [] and settings.problems(example) == []


def test_the_runner_starts_on_a_small_config(tmp_path):
    example = json.loads((TOP / "examples/routing.example.json").read_text())
    path = tmp_path / "routing.json"; (tmp_path / "root").mkdir()
    path.write_text(json.dumps({k: example[k] for k in ("lanes", "kinds", "repos")} | {"schedule": {"total": 2}}))
    r = subprocess.run([sys.executable, "-c", "from swarm.app import runner; r = runner(); print(r.TOTAL, r.POLL, r.GO_STOP)"], capture_output=True, text=True,
                       env={**os.environ, "SWARM_ROUTING": str(path), "SWARM_ROOT": str(tmp_path / "root"), "PYTHONPATH": str(TOP / "src")})
    assert r.stdout.split() == ["2", "5", "{}"], r.stderr


def test_code_reads_only_listed_settings():
    used = set()
    for p in (TOP / "src").rglob("*.py"):
        used |= set(re.findall(r"settings\.(?:get|path)\(\"([\w.]+)\"", p.read_text()))
    assert used <= set(settings.SETTINGS), used - set(settings.SETTINGS)
