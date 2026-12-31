"""`swarm init` on a clean HOME: config from the example once, queue/out/work dirs, missing items, next command."""
import json, pathlib, subprocess, sys

CODE = pathlib.Path(__file__).resolve().parents[1]


def _bins(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    for n in ("git", "uv", "python3"):
        p = d / n
        p.write_text(f'#!/bin/sh\necho "{n} 1.0.0"\n')
        p.chmod(0o755)
    return d


def _run(tmp_path):
    home, state = tmp_path / "home", tmp_path / "state"
    env = {"HOME": str(home), "PATH": str(_bins(tmp_path)), "SWARM_ROOT": str(state),
           "SWARM_UV_RUN": "1", "SWARM_COPY_ACTS": "1"}
    r = subprocess.run([sys.executable, str(CODE / "swarm"), "init"], env=env, capture_output=True, text=True, timeout=60)
    return r, home, state


def test_init_on_clean_home_creates_config_dirs_and_reports_missing(tmp_path):
    r, home, state = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    cfg = home / ".config" / "swarm" / "routing.json"
    assert cfg.read_text() == (CODE / "examples/routing.example.json").read_text()
    assert all((state / n).is_dir() for n in ("queue", "out", "work"))
    out = r.stdout
    assert f"config: created {cfg}" in out
    assert out.count("queue/: created") == 1 and "out/: created" in out and "work/: created" in out
    assert "cli: claude" in out and "missing" in out and "npm install -g @anthropic-ai/claude-code" in out
    assert "cli: opencode" in out and "without it: opencode lanes cannot run" in out
    assert "key missing:" in out and "opencode.key" in out
    assert "systemd missing:" in out and "loginctl enable-linger" in out
    assert "next: ./swarm doctor" in out


def test_init_never_overwrites_an_existing_config(tmp_path):
    home = tmp_path / "home"
    cfg = home / ".config" / "swarm" / "routing.json"
    cfg.parent.mkdir(parents=True)
    sentinel = json.dumps({"lanes": {"local": {"tool": "claude", "model": "sonnet", "key": "/no/such/key"}}})
    cfg.write_text(sentinel)
    r, _, state = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert cfg.read_text() == sentinel
    assert f"config: kept {cfg} (already exists)" in r.stdout
    assert "key missing: lane local key (/no/such/key)" in r.stdout
    assert "lane local opencode key" not in r.stdout
    assert all((state / n).is_dir() for n in ("queue", "out", "work"))
