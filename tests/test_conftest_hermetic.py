"""The shared test foundation: a deterministic clock, a session git template, and isolation from the host's env."""
import os
import pathlib
import subprocess
import sys
import time
import types

from conftest import FakeClock, REPO, clone_repo, git, mkrepo


def test_fake_clock_controls_time_and_sleep_without_waiting(fake_clock, monkeypatch):
    assert fake_clock.now() == 1_700_000_000.0
    assert time.time() == fake_clock.now()
    assert time.time_ns() == int(fake_clock.now() * 1_000_000_000)
    started = time.monotonic()
    time.sleep(3600)
    assert time.monotonic() - started < 0.5
    assert fake_clock.now() == 1_700_003_600.0
    assert fake_clock.advance(10.5) == 1_700_003_610.5
    assert time.time() == 1_700_003_610.5


def test_fake_clock_patches_imported_time_functions(monkeypatch):
    clock = FakeClock(start=42.0)
    mod = types.SimpleNamespace(time=lambda: 0.0, sleep=lambda s: None)
    assert clock.patch(monkeypatch, mod) is clock
    assert mod.time() == 42.0
    mod.sleep(8)
    assert mod.time() == clock.now() == 50.0
    assert time.time() == 50.0 and time.sleep(2) is None and time.time() == 52.0


def test_git_template_is_bare_and_preconfigured(git_template):
    assert (git_template / ".git").is_dir()
    assert git(git_template, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert git(git_template, "config", "user.name").strip() == "t"
    assert git(git_template, "config", "user.email").strip() == "t@t"
    assert (git_template / "a.txt").read_text() == "base\n"


def test_two_clones_have_independent_branches_and_commits(git_template, tmp_path):
    a, b = clone_repo(tmp_path / "a", git_template), clone_repo(tmp_path / "b", git_template)
    base = git(a, "rev-parse", "HEAD").strip()
    assert git(b, "rev-parse", "HEAD").strip() == base
    git(a, "checkout", "-qb", "lane/a-only")
    (a / "b.txt").write_text("a\n")
    git(a, "add", "b.txt")
    git(a, "commit", "-qm", "a work")
    assert git(a, "rev-parse", "HEAD").strip() != base
    assert git(b, "rev-parse", "HEAD").strip() == base
    assert git(b, "branch", "--list", "lane/a-only").strip() == ""
    git(b, "checkout", "-qb", "lane/b-only")
    (b / "c.txt").write_text("b\n")
    git(b, "add", "c.txt")
    git(b, "commit", "-qm", "b work")
    assert git(a, "branch", "--list", "lane/b-only").strip() == ""
    assert git(git_template, "rev-parse", "HEAD").strip() == base
    assert git(git_template, "branch", "--list", "lane/*").strip() == ""
    assert not (a / "c.txt").exists() and not (b / "b.txt").exists()


def test_mkrepo_clones_from_template_and_preserves_filled_dir_compatibility(git_template, tmp_path, monkeypatch):
    template_head = git(git_template, "rev-parse", "HEAD").strip()
    plain = mkrepo(tmp_path / "plain")
    assert (plain / "a.txt").read_text() == "base\n"
    assert git(plain, "rev-parse", "HEAD").strip() == template_head

    def no_subprocess(*args, **kw):
        raise AssertionError("mkrepo must copy the session template, not run git init/clone per call")

    monkeypatch.setattr(subprocess, "run", no_subprocess)
    started = time.monotonic()
    clones = [mkrepo(tmp_path / f"fast{i}") for i in range(20)]
    elapsed = time.monotonic() - started
    assert all((c / ".git").is_dir() for c in clones)
    assert elapsed < 2.0, f"20 mkrepo clones took {elapsed:.2f}s"
    monkeypatch.undo()

    filled = tmp_path / "filled"
    filled.mkdir()
    (filled / "keep.txt").write_text("first\n")
    repo = mkrepo(filled)
    assert (repo / "a.txt").read_text() == "base\n"
    log = git(repo, "log", "--format=%s").splitlines()
    assert log == ["base"]
    assert git(repo, "show", "HEAD:keep.txt").strip() == "first"


def test_host_home_and_routing_are_isolated():
    import testguard
    testguard.install()
    assert getattr(sys, "_swarm_testguard", False)
    home = pathlib.Path(os.environ["HOME"])
    assert home != pathlib.Path("/nonexistent/host-home")
    routing = pathlib.Path(os.environ["SWARM_ROUTING"])
    assert routing.is_file() and routing != pathlib.Path("/nonexistent/host-routing.json")
    assert home.name.startswith("swarm-test-home-")

    script = (
        "import json, os, pathlib, sys\n"
        f"sys.path[:0] = [{str(REPO / 'tests')!r}, {str(REPO / 'src')!r}, {str(REPO)!r}]\n"
        "import conftest\n"
        "assert os.environ['HOME'] == conftest.os.environ['HOME']\n"
        "home = pathlib.Path(os.environ['HOME'])\n"
        "assert os.environ['HOME'] != '/nonexistent/host-home'\n"
        "assert home.name.startswith('swarm-test-home-')\n"
        "routing = pathlib.Path(os.environ['SWARM_ROUTING'])\n"
        "assert str(routing) != '/nonexistent/host-routing.json' and routing.is_file()\n"
        "cfg = json.loads(routing.read_text())\n"
        "assert cfg['site']['launcher'] == 'launcher-a'\n"
        "assert getattr(sys, '_swarm_testguard', False)\n"
        "print('isolated')\n"
    )
    import site

    py_paths = [p for p in (site.getusersitepackages(), os.environ.get("PYTHONPATH", "")) if p and (p == os.environ.get("PYTHONPATH", "") or pathlib.Path(p).is_dir())]
    env = {**os.environ, "HOME": "/nonexistent/host-home", "SWARM_ROUTING": "/nonexistent/host-routing.json"}
    if py_paths:
        env["PYTHONPATH"] = os.pathsep.join(py_paths)
    r = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "isolated" in r.stdout
