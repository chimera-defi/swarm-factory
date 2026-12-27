"""Every optional setting has one row: a neutral default, a meaning, and a line in the reference page."""
import ast
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

from swarm.core import config, paths, settings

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


def _runtime_settings_keys():
    def texts():
        files = [*(TOP / "src" / "swarm").rglob("*.py"), *(TOP / "scripts").rglob("*.py"),
                 *(TOP / "scripts").rglob("*.sh"), TOP / "scripts" / "swarm-land"]
        out = {}
        for p in files:
            if p.name == "settings.py":
                continue
            text = p.read_text()
            if p.name == "config.py":
                lines = text.splitlines()
                for n in ast.parse(text).body:
                    if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in ("SITE_NEUTRAL", "TUNING_DEFAULTS") for t in n.targets):
                        for i in range(n.lineno - 1, n.end_lineno):
                            lines[i] = ""
                text = "\n".join(lines)
            out[p] = text
        return out
    files, used = texts(), set()
    whole = "\n".join(files.values())
    for key in settings.SETTINGS:
        if re.search(r'["\']' + re.escape(key) + r'["\']', whole):
            used.add(key)
    for m in re.finditer(r'(?:site|site_path|role)\(\s*["\'](\w+)["\']', whole):
        if m.group(1) != "swarm":
            used.add("site." + m.group(1))
    for m in re.finditer(r'_block\(\s*["\'](\w+)["\']\s*\)\.get\(\s*["\'](\w+)["\']', whole):
        used.add(f"{m.group(1)}.{m.group(2)}")
    for m in re.finditer(r'\bcfg\(\s*["\'](\w+)["\']', files[TOP / "src" / "swarm" / "boxes" / "agent37.py"]):
        used.add("agent37." + m.group(1))
    for m in re.finditer(r'\bcfg\(\s*["\'](\w+)["\']', files[TOP / "src" / "swarm" / "boxes" / "ssh.py"]):
        used.add("sandbox.ssh." + m.group(1))
    for m in re.finditer(r'\bcfg\(\s*["\'](\w+)["\']', files[TOP / "src" / "swarm" / "boxes" / "providers" / "docker.py"]):
        used.add("sandbox.docker." + m.group(1))
    for m in re.finditer(r'agent37\.cfg\(\s*["\'](\w+)["\']', whole):
        used.add("agent37." + m.group(1))
    for m in re.finditer(r'\b_sched\(\s*["\'](\w+)["\']', whole):
        used.add("schedule." + m.group(1))
    for m in re.finditer(r'f"(agent37|schedule|rebalance|ops|media)\.\{k\}"[^\n]*?for k in \(([^)]*)\)', whole):
        for k in re.findall(r'"(\w+)"', m.group(2)):
            used.add(m.group(1) + "." + k)
    for m in re.finditer(r'SETTINGS\["([\w.]+?)\." \+ k\][^\n]*?for k in \(([^)]*)\)', whole):
        for k in re.findall(r'"(\w+)"', m.group(2)):
            used.add(m.group(1) + "." + k)
    for m in re.finditer(r'_setting\([^,\n]+,\s*["\'](\w+)["\']', whole):
        used.add("media." + m.group(1))
    for m in re.finditer(r'(?:config|_config|routing)\.tuning\([^,\n]+,\s*["\'](\w+)["\']', whole):
        used.add("tuning." + m.group(1))
    for m in re.finditer(r'\bT\(\s*["\'](\w+)["\']', whole):
        used.add("tuning." + m.group(1))
    for m in re.finditer(r'\bT\(k\)[^\n]*?for k in \(([^)]*)\)', whole):
        for k in re.findall(r'"(\w+)"', m.group(1)):
            used.add("tuning." + k)
    prompt = files[TOP / "src" / "swarm" / "core" / "prompt.py"]
    for m in re.finditer(r'(?:rt|base|c)\.get\(\s*["\'](\w+)["\']', prompt):
        used.add("frames." + m.group(1))
    for m in re.finditer(r'(?:conf\(\)|c)\[\s*["\'](\w+)["\']', prompt):
        used.add("frames." + m.group(1))
    for m in re.finditer(r'\btick\.get\(\s*["\'](\w+)["\']', whole):
        used.add("tick." + m.group(1))
    for m in re.finditer(r'\bconf\.get\(\s*["\'](\w+)["\']', files[TOP / "src" / "swarm" / "addons" / "media.py"]):
        used.add("media." + m.group(1))
    for m in re.finditer(r'get\(\s*["\'](\w+)["\']\s*\)\s*or\s*\{\}\)\.get\(\s*["\'](\w+)["\']', whole):
        used.add(f"{m.group(1)}.{m.group(2)}")
    return used, whole


def test_every_declared_setting_is_read_by_a_runtime_consumer():
    used, whole = _runtime_settings_keys()
    allow = ("sandbox.ssh.",)
    missing = [k for k in settings.SETTINGS if k not in used and not k.startswith(allow)]
    assert not missing, f"settings declared and never read: {missing}"
    lane_missing = [k for k in settings.LANE_SETTINGS if not re.search(r'["\']' + re.escape(k) + r'["\']', whole)]
    assert not lane_missing, f"lane settings declared and never read: {lane_missing}"


def test_mirror_keeps_tools_and_drops_host_instructions(tmp_path, monkeypatch):
    """Keyed host jobs must not load the host opencode.json's instruction files; the rest of ~/.config stays reachable."""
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
