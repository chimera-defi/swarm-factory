"""ASKS 920 follow-up (12-27): below the queue floor a stale sweep on a repo nothing changed since its last pass must still fill the empty queue."""
import importlib.util, os, pathlib, re, subprocess, time, types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(cwd, *a):
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def _mkrepo(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("x" * 3000)
    _git(repo, "add", "-A")
    e = dict(os.environ, GIT_AUTHOR_DATE="2020-01-01T00:00:00Z", GIT_COMMITTER_DATE="2020-01-01T00:00:00Z")
    r = subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], capture_output=True, text=True, env=e)
    assert r.returncode == 0, r.stderr
    return repo


def _fill_module():
    spec = importlib.util.spec_from_file_location("fillmod_standfill", os.path.join(REPO, "src/swarm/fill.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def _root(tmp_path):
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True, exist_ok=True)
    return root


def test_stale_sweep_fills_the_empty_queue_below_the_floor(tmp_path):
    repo = _mkrepo(tmp_path)
    root = _root(tmp_path)
    now = time.time()
    done = root / "done" / "sec-repo-t122712.md"
    done.write_text("cwd: %s\nlane: any\nwork\n" % repo)
    t = now - 12 * 3600          # older than fill.swarm_repeat_h (6 h)
    os.utime(done, (t, t))
    fm = _fill_module()
    fm.ROOT = root
    fm.UNOWNED, fm.PRIVATE, fm.HOLD, fm.LANDING = set(), [], set(), []
    fm.ONLY, fm.OWNED, fm.ROUND = None, set(), "t1"
    fm.DUE = "sec:repo"
    queued = []
    class FakeSw:
        def dup_of(self, *a, **k): return False
        def cmd_add(self, ns): queued.append(ns.id); return True
        def header(self, b): return ("", "key")
    fm._swarm = lambda: FakeSw()
    fm.FLOOR = True            # standing_fill passes SWARM_SWEEP_FLOOR below the floor
    n = fm.add("sec-repo", str(repo), "any", "work")
    assert n == 1 and queued, "below the floor the stale sweep must queue"
    fm.FLOOR = False           # above the floor the no-new-commit rule still holds
    queued.clear()
    fm.add("sec-repo", str(repo), "any", "work")
    assert not queued, "no new commit: no repeat above the floor"
