"""swarm.core.clean directly on temp repos/worktrees (no ops_loop): merged clean removed, dirty/pinned kept."""
import contextlib
import os
import pathlib
import shutil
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


def age(w, t):
    for dp, ds, fs in os.walk(w):
        for x in ds + fs:
            os.utime(os.path.join(dp, x), (t, t), follow_symlinks=False)
    os.utime(w, (t, t))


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
        self.live_texts = []

    def load_routing(self): return {}
    def read(self, p, default=""):
        try: return pathlib.Path(p).read_text()
        except OSError: return default
    def put(self, name, text): (self.root / name).write_text(text)
    def post(self, st, to, text): return True
    def log_line(self, *a): pass
    def status_stamp(self): return "2026-01-01T00:00Z"
    def training(self): return False
    def tidy_owner(self, repo): return ""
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
        return {"cwds": [], "cmds": [], "procs": [], "stems": [], "texts": self.live_texts,
                "landed": set(), "ready": set()}
    def gather_live(self, root=None): return self.gather(root)
    def reflog_tips(self, repo, d): return []
    def pin(self, repo, name, tips): return True
    def pin_tidy(self, repo, name, sha):
        if not sha: return False
        return subprocess.run(["git", "-C", str(repo), "update-ref", f"refs/swarm-pin/{name}", sha],
                              capture_output=True).returncode == 0
    def pin_dirty(self, repo, name, d): return ""
    def archive_ignored(self, name, d, ignored):
        dst_root = self.root / "work-archive" / name
        for e in ignored:
            src = os.path.join(str(d), *e.split("/"))
            dst = dst_root / e
            dst.parent.mkdir(parents=True, exist_ok=True)
            if os.path.isdir(src): shutil.copytree(src, dst, dirs_exist_ok=True)
            elif os.path.exists(src): shutil.copy2(src, dst)
        return True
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


def wt(root, repo, name, *, merged=False, dirty=False, when=None):
    w = root / "work" / name
    git(repo, "worktree", "add", "-q", "-b", f"lane/{name}-swarm", str(w))
    when = time.time() - 3 * 3600 if when is None else when
    commit(w, name, when)
    if merged:
        git(repo, "merge", "--no-ff", "-q", "-m", f"merge {name}", f"lane/{name}-swarm")
    if dirty: (w / "a.txt").write_text("dirty")
    age(w, when)
    return w


def test_merged_clean_worktree_removed_and_pinned(env):
    root, repo, e = env
    w = wt(root, repo, "m", merged=True)
    tip = git(w, "rev-parse", "HEAD").strip()
    clean.tidy({}, dry=True, conf=CONF, env=e)
    tsv = (root / "out" / "tidy-dry.tsv").read_text()
    assert "work/m\tmerged\t" in tsv
    assert w.exists()
    line = clean.tidy({}, dry=False, conf=CONF, env=e)
    assert not w.exists() and "work/m" not in git(repo, "worktree", "list")
    assert git(repo, "rev-parse", "--verify", "refs/swarm-pin/m").strip() == tip
    assert "worktrees removed" in line


def test_dirty_worktrees_kept(env):
    root, repo, e = env
    recent = wt(root, repo, "rd", merged=True, dirty=True)
    old = wt(root, repo, "od", merged=True, dirty=True, when=time.time() - 2 * 86400)
    clean.tidy({}, dry=True, conf=CONF, env=e)
    tsv = (root / "out" / "tidy-dry.tsv").read_text()
    assert "work/rd\tdirty <24h\t" in tsv
    line = clean.tidy({}, dry=False, conf=CONF, env=e)
    assert "dirty, not pinned" in line
    assert recent.exists() and (recent / "a.txt").read_text() == "dirty"
    assert old.exists() and (old / "a.txt").read_text() == "dirty"


def test_pinned_live_brief_worktree_kept(env):
    root, repo, e = env
    w = wt(root, repo, "pinned", merged=True)
    e.live_texts = [f"work/pinned"]
    clean.tidy({}, dry=True, conf=CONF, env=e)
    tsv = (root / "out" / "tidy-dry.tsv").read_text()
    assert "work/pinned\tin use\t" in tsv
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert w.exists()


def test_clean_checkouts_under_tmp_go_after_an_idle_day(env, monkeypatch, tmp_path):
    root, repo, e = env
    tmp = tmp_path / "scratch"
    tmp.mkdir()
    monkeypatch.setattr(clean, "TMP", os.path.realpath(tmp))
    old, now = time.time() - 2 * 86400, time.time()
    made = {}
    for d, when in ((tmp / "idle", old), (tmp / "dirty", old), (tmp / "recent", now), (tmp / "named", old), (tmp_path / "elsewhere", old)):
        git(repo, "worktree", "add", "-q", "--detach", str(d))
        commit(d, d.name, when)
        if d.name == "dirty": (d / "a.txt").write_text("not committed")
        age(d, when)
        made[d.name] = d
    tip = git(made["idle"], "rev-parse", "HEAD").strip()
    e.live_texts = [f"cwd: {os.path.realpath(made['named'])}\nlane: any\n"]
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert sorted(n for n, d in made.items() if d.exists()) == ["dirty", "elsewhere", "named", "recent"]
    assert git(repo, "rev-parse", "--verify", "refs/swarm-pin/idle").strip() == tip


def test_tidy_leftover_dir_accepts_str_path(tmp_path):
    assert clean.tidy_leftover_dir(str(tmp_path / "missing")) is False


@pytest.fixture
def ops(env, swarm_stack, monkeypatch):
    """The wired tidy (real pinning and consume rules) on the same temp root."""
    from conftest import lane
    swarm_stack({"plain": lane()})
    import ops_loop as o
    root, repo, _ = env
    monkeypatch.setattr(o, "ROOT", root)
    monkeypatch.setattr(o.sw, "load", lambda: {"lanes": {}})
    monkeypatch.setattr(o.os, "getloadavg", lambda: (1.0, 1.0, 1.0))
    monkeypatch.setattr(o, "post", lambda *a: True)
    return o, root, repo


def test_old_dirty_worktree_goes_only_with_everything_pinned(ops):
    o, root, repo = ops
    w = wt(root, repo, "dk", when=time.time() - 3 * 86400)
    (w / "a.txt").write_text("staged only")
    git(w, "add", "a.txt")
    (w / "a.txt").write_text("dirty work")
    (w / "new.txt").write_text("untracked")
    nested = w / "nested"
    nested.mkdir()
    git(nested, "init", "-q")   # its commits would not be in a pin
    commit(nested, "n", time.time())
    age(w, time.time() - 2 * 86400)
    o.tidy({}, dry=False)
    assert w.exists()
    o.rmtree(nested)
    age(w, time.time() - 2 * 86400)
    o.tidy({}, dry=False)
    assert not w.exists()
    assert git(repo, "show", "refs/swarm-pin/dk:new.txt") == "untracked"
    assert git(repo, "show", "refs/swarm-pin/dk:a.txt") == "dirty work"
    assert git(repo, "show", "refs/swarm-pin/dk^2:a.txt") == "staged only"


def test_scratch_is_deleted_only_inside_tidy_roots_after_its_consumer_ok(ops, tmp_path):
    o, root, repo = ops
    outside, probe = tmp_path / "outside", root / "out" / "probe"
    for d in (outside, probe):
        d.mkdir()
        (d / "keep").write_text("k")
    (root / "done" / "c1.md").write_text(f"cwd: {repo}\nlane: any\nconsumes: {outside}\nx\n")
    (root / "done" / "c2.md").write_text(f"cwd: {repo}\nlane: any\nconsumes: {probe}\nx\n")
    (root / "STATUS.tsv").write_text("00:00Z\tfree\tc1\tok\n00:00Z\tfree\tc2\tfail rc=1\n")
    o.tidy({}, dry=False)
    assert outside.exists() and probe.exists()
    with open(root / "STATUS.tsv", "a") as f:
        f.write("00:01Z\tfree\tc2\tok\tcommits=1\n")
    o.tidy({}, dry=False)
    assert outside.exists() and not probe.exists()


def test_finished_train_worktrees_with_nothing_unlanded_go(env):
    """A land-* worktree goes when a landing record proves it or every patch is on main; unlanded ones stay."""
    root, repo, e = env
    rec, picked, open_, merge = (wt(root, repo, n) for n in ("land-rec", "land-picked", "land-open", "land-merge"))
    (repo / "other").write_text("o")   # main moves, so the pick below is a new sha
    git(repo, "add", "other")
    git(repo, "commit", "-qm", "other")
    git(repo, "cherry-pick", "lane/land-picked-swarm")
    git(merge, "reset", "-q", "--hard", "lane/land-picked-swarm")
    git(merge, "merge", "-q", "--no-ff", "--no-commit", "main")
    (merge / "resolution").write_text("only in the merge commit")
    git(merge, "add", "resolution")
    git(merge, "commit", "-qm", "merge")
    age(merge, time.time() - 3 * 3600)
    ancestor = e.landed_proof
    e.landed_proof = lambda repo, branch, base, status_file=None: (
        (True, "train-row") if branch == "lane/land-rec-swarm" else ancestor(repo, branch, base))
    tip = git(picked, "rev-parse", "HEAD").strip()
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert [w.exists() for w in (rec, picked, open_, merge)] == [False, False, True, True]
    assert git(repo, "rev-parse", "lane/land-picked-swarm").strip() == tip


def test_a_branch_proven_once_is_not_proven_again_until_it_moves(env):
    root, repo, e = env
    w = wt(root, repo, "job", merged=True)
    asked, prove = [], e.landed_proof
    e.landed_proof = lambda repo, branch, base, status_file=None: (asked.append(branch), prove(repo, branch, base))[1]
    sweep = lambda: (asked.clear(), clean.tidy_reconcile({}, [str(repo)], False, e)[1], list(asked))[1:]
    (root / clean.PROVEN).write_text("[]")   # a damaged file means prove again, not a crash
    assert "lane/job-swarm" in sweep()[0]
    assert sweep() == ({"main", "lane/job-swarm"}, [])
    commit(w, "more", time.time())
    assert sweep() == ({"main"}, [])   # moved and unmerged: no longer landed
    git(repo, "merge", "-q", "--no-ff", "-m", "again", "lane/job-swarm")
    assert sorted(sweep()[1]) == ["lane/job-swarm", "main"]


def test_tidy_packs_old_out_files_per_day_then_removes_them(env):
    root, repo, e = env
    out = root / "out"
    t = time.time() - 40 * 86400
    log = out / "old.x.log"; log.write_text("line\n"); os.utime(log, (t, t))
    d = out / "old.files"; d.mkdir(); (d / "a.txt").write_text("a\n"); os.utime(d, (t, t)); os.utime(d / "a.txt", (t, t))
    clean.tidy({}, dry=False, conf=CONF, env=e)
    arc = out / "archive" / (time.strftime("%Y-%m-%d", time.gmtime(t)) + ".tar.zst")
    assert arc.is_file() and not log.exists() and not d.exists()
    assert {"old.x.log", "old.files/a.txt"} <= clean._archive_names(arc)
    js = out / "late.x.session.json"; js.write_text("{}"); os.utime(js, (t, t))   # a later pass adds to the same day
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert not js.exists() and {"old.x.log", "old.files/a.txt", "late.x.session.json"} <= clean._archive_names(arc)
    arc.write_bytes(arc.read_bytes()[:-20])   # a damaged archive is not overwritten and the new file stays
    late = out / "later.x.log"; late.write_text("x\n"); os.utime(late, (t, t)); size = arc.stat().st_size
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert late.exists() and arc.stat().st_size == size and not list(arc.parent.glob(".*.tmp"))


def test_tidy_failed_pack_keeps_originals(env, monkeypatch):
    root, repo, e = env
    out = root / "out"; t = time.time() - 40 * 86400
    log = out / "bad.x.log"; log.write_text("line\n"); os.utime(log, (t, t))
    monkeypatch.setattr(clean, "_pack_out_archive", lambda *a: False)
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert log.exists() and not (out / "archive").exists()


def test_tidy_expires_archives_after_190_days(env):
    root, repo, e = env
    adir = root / "out" / "archive"; adir.mkdir()
    old, recent = adir / "2020-01-01.tar.zst", adir / "2026-12-01.tar.zst"
    old.write_bytes(b"x"); recent.write_bytes(b"y")
    os.utime(old, (time.time() - 191 * 86400,) * 2)
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert not old.exists() and recent.exists()
