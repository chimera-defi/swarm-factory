"""tidy skips worktrees a systemd user unit names in WorkingDirectory or ExecStart."""
import contextlib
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


class Env:
    def __init__(self, root, repo):
        self.root, self.repo = root, repo
        self.status_file = lambda r: pathlib.Path(r) / "STATUS.tsv"
        self.landed_file = lambda r: pathlib.Path(r) / "landed.txt"
        self.land_ready_file = lambda r: pathlib.Path(r) / "LAND_READY.tsv"
        self.telemetry_file = lambda r: pathlib.Path(r) / "telemetry.db"

    def load_routing(self): return {}
    def read(self, p, default=""):
        try: return pathlib.Path(p).read_text()
        except OSError: return default
    def put(self, name, text): (self.root / name).write_text(text)
    def post(self, st, to, text): return True
    def log_line(self, *a): pass
    def status_stamp(self): return "2026-01-01T00:00Z"
    def training(self): return False
    def tidy_routing(self): return {}
    def tidy_repos(self, R=None, extra=()): return [str(self.repo)]
    def archive_hook(self, root): return ""
    def landed_proof(self, repo, branch, base, status_file=None):
        r = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", branch, base],
                           capture_output=True, text=True)
        return (r.returncode == 0, "" if r.returncode == 0 else "not merged")
    def log_no_landed(self, root, branch, how): pass
    def landed_lock(self, root): return contextlib.nullcontext()
    def archived_landed(self, root): return set()
    def credit_lands(self, branches): pass
    def gq(self, d, *a):
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(d), *a], capture_output=True, text=True,
                           errors="surrogateescape", stdin=subprocess.DEVNULL)
        return r.stdout if r.returncode == 0 else None
    def du(self, p):
        out = subprocess.run(["du", "-sk", str(p)], capture_output=True, text=True).stdout.split()
        return int(out[0]) * 1024 if out else 0
    def newest(self, d):
        best = 0.0
        for r, ds, fs in os.walk(d):
            ds[:] = [x for x in ds if x not in clean.REGEN]
            for f in fs:
                try: best = max(best, os.lstat(os.path.join(r, f)).st_mtime)
                except OSError: pass
        return best
    def gather(self, root=None):
        return {"cwds": [], "cmds": [], "procs": [], "stems": [], "texts": [], "landed": set(), "ready": set()}
    def gather_live(self, root=None): return self.gather(root)
    def reflog_tips(self, repo, d): return []
    def pin(self, repo, name, tips): return True
    def pin_tidy(self, repo, name, sha):
        if not sha: return False
        return subprocess.run(["git", "-C", str(repo), "update-ref", f"refs/swarm-pin/{name}", sha],
                              capture_output=True).returncode == 0
    def pin_dirty(self, repo, name, d): return ""
    def archive_ignored(self, name, d, ignored): return True
    def niced(self, *cmd):
        r = subprocess.run([str(x) for x in cmd], capture_output=True, text=True)
        return r.returncode, (r.stdout + r.stderr).strip()
    def rmtree(self, p): return self.niced("rm", "-rf", str(p))[0]
    def _tidy_run(self, st, dry=False, conf=None, now=None):
        return clean._tidy_run(st, dry, conf, now, self)


@pytest.fixture
def env(tmp_path):
    root, repo = tmp_path / "swarm", tmp_path / "repo"
    for d in ("queue", "taken", "done", "work", "out"): (root / d).mkdir(parents=True)
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README").write_text("x")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init", env={**os.environ, "GIT_AUTHOR_DATE": "@1577836800 +0000", "GIT_COMMITTER_DATE": "@1577836800 +0000"})
    return root, repo, Env(root, repo)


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
