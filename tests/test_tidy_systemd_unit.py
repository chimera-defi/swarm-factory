"""tidy skips worktrees a systemd user unit names in WorkingDirectory or ExecStart."""
import os
import pathlib
import subprocess
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.core import clean  # noqa: E402

CONF = {"out_days": 14, "min_free_pct": 0, "work_max_gb": 100000, "roots": [], "load_max": 1e9}


def git(cwd, *a, env=None):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(cwd), *a],
                          check=True, capture_output=True, text=True, env=env).stdout


def commit(w, name, when):
    env = {**os.environ, "GIT_AUTHOR_DATE": f"@{int(when)} +0000", "GIT_COMMITTER_DATE": f"@{int(when)} +0000"}
    (w / "a.txt").write_text(name)
    git(w, "add", "a.txt")
    git(w, "commit", "-qm", name, env=env)


from test_core_clean import Env as CoreCleanEnv, make_clean_env


class Env(CoreCleanEnv):
    def gather(self, root=None):
        return {"cwds": [], "cmds": [], "procs": [], "stems": [], "texts": [], "landed": set(), "ready": set()}

    def archive_ignored(self, name, d, ignored): return True

@pytest.fixture
def env(tmp_path):
    return make_clean_env(tmp_path, Env)


def add_wt(root, repo, name, where, merged=True):
    w = pathlib.Path(where) / name
    git(repo, "worktree", "add", "-q", "-b", f"lane/{name}-swarm", str(w))
    when = time.time() - 3 * 3600
    commit(w, name, when)
    if merged:
        git(repo, "merge", "--no-ff", "-q", "-m", f"merge {name}", f"lane/{name}-swarm")
    for dp, ds, fs in os.walk(w):
        for x in ds + fs:
            os.utime(os.path.join(dp, x), (when, when), follow_symlinks=False)
    os.utime(w, (when, when))
    return w


def unit_file(home, wt):
    d = home / ".config" / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    (d / "keep.service").write_text(
        f"[Service]\nWorkingDirectory={wt}\nExecStart={wt}/.venv/bin/python -B -m x.run\n")


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    return home


def test_tidy_keeps_a_worktree_a_systemd_unit_names(env, tmp_path, isolated_home):
    root, repo, e = env
    kept = add_wt(root, repo, "keep", root / "work")
    outside = tmp_path / "outside"
    outside.mkdir()
    other = add_wt(root, repo, "other", outside)
    unit_file(isolated_home, kept)
    line = clean.tidy({}, dry=True, conf=CONF, env=e)
    assert "systemd unit" in line
    assert kept.exists() and other.exists()
    line = clean.tidy({}, dry=False, conf=CONF, env=e)
    assert kept.exists(), "unit-named worktree must survive tidy"
    assert not other.exists(), "worktree no unit names is still tidied"
    assert "systemd unit" in line
