"""swarm.core.clean directly on temp repos/worktrees (no ops_loop): merged clean removed, dirty/pinned kept."""
import contextlib
import gzip
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.core import clean, tmp_scan  # noqa: E402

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
    def gather(self, root=None, read_briefs=True):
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


def make_clean_env(tmp_path, cls=Env):
    root, repo = tmp_path / "swarm", tmp_path / "repo"
    for d in ("queue", "taken", "done", "work", "out"): (root / d).mkdir(parents=True)
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README").write_text("x")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init", env={**os.environ, "GIT_AUTHOR_DATE": "@1577836800 +0000", "GIT_COMMITTER_DATE": "@1577836800 +0000"})
    return root, repo, cls(root, repo)


@pytest.fixture
def env(tmp_path):
    return make_clean_env(tmp_path)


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


def test_tidy_keeps_worktrees_named_by_systemd_user_units(env, monkeypatch, tmp_path):
    root, repo, e = env
    home = tmp_path / "home"
    ud = home / ".config" / "systemd" / "user"
    (ud / "svc.service.d").mkdir(parents=True)
    wd = wt(root, repo, "wd", merged=True)
    ex = wt(root, repo, "ex", merged=True)
    ef = wt(root, repo, "ef", merged=True)
    gone = wt(root, repo, "gone", merged=True)
    (ud / "svc.service").write_text(f"[Service]\nWorkingDirectory=%h/../swarm/work/wd\nEnvironmentFile=-%h/../swarm/work/ef/env\n")
    (ud / "svc.service.d" / "drop.conf").write_text(f"[Service]\nExecStartPre=-/usr/bin/true {ex}\nExecStart=/bin/sh %h/../swarm/work/ex/run.sh -\n")
    monkeypatch.setenv("HOME", str(home))
    clean.tidy({}, dry=False, conf=CONF, env=e)
    for w in (wd, ex, ef):
        assert w.exists() and str(w) in git(repo, "worktree", "list")
    assert not gone.exists()
    assert not (root / "out" / "tidy-dry.tsv").exists() or "wd" not in (root / "out" / "tidy-dry.tsv").read_text()


def test_finished_lanes_on_base_skip_grace_period(env):
    root, repo, e = env
    now = time.time()
    jobs = {"landed": "dropped", "pending": "reviewed", "live": "ok", "edited": "ok", "running": "start"}
    trees = {name: wt(root, repo, name, merged=name != "pending", dirty=name == "edited", when=now)
             for name in jobs}
    e.live_texts = ["cwd: work/live"]
    e.put("STATUS.tsv", "".join(f"00:00Z\tfree\t{name}\t{state}\n" for name, state in jobs.items()))
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert {name for name, tree in trees.items() if tree.exists()} == set(jobs) - {"landed"}
    assert git(repo, "rev-parse", "refs/swarm-pin/landed") == git(repo, "rev-parse", "lane/landed-swarm")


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
    from swarm import ops_loop as o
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


def test_old_dirty_worktree_outside_work_is_pinned_and_removed(ops, tmp_path):
    o, root, repo = ops
    wt(root, repo, "anchor", merged=True)
    proj = tmp_path / "projects"; proj.mkdir()
    old, recent = proj / "od", proj / "rd"
    now = time.time()
    for d, when in ((old, now - 3 * 86400), (recent, now)):
        git(repo, "worktree", "add", "-q", "-b", f"lane/{d.name}-swarm", str(d))
        commit(d, d.name, when)
        (d / "a.txt").write_text("dirty " + d.name)
        age(d, when)
    o.tidy({}, dry=True)
    tsv = (root / "out" / "tidy-dry.tsv").read_text()
    assert f"{old}\tdirty >24h (pinned)\t" in tsv
    assert f"{recent}\tdirty <24h\t" in tsv
    o.tidy({}, dry=False)
    assert not old.exists() and recent.exists()
    assert git(repo, "show", "refs/swarm-pin/od:a.txt").strip() == "dirty od"


def test_old_dirty_detached_worktree_outside_work_is_pinned_and_removed(ops, tmp_path):
    o, root, repo = ops
    wt(root, repo, "anchor", merged=True)
    proj = tmp_path / "projects"; proj.mkdir()
    old, recent = proj / "odd", proj / "rdd"
    now = time.time()
    for d, when in ((old, now - 3 * 86400), (recent, now)):
        git(repo, "worktree", "add", "-q", "--detach", str(d))
        commit(d, d.name, when)
        (d / "a.txt").write_text("dirty " + d.name)
        age(d, when)
    o.tidy({}, dry=True)
    tsv = (root / "out" / "tidy-dry.tsv").read_text()
    assert f"{old}\tdirty >24h (pinned)\t" in tsv
    assert f"{recent}\tdirty <24h\t" in tsv
    o.tidy({}, dry=False)
    assert not old.exists() and recent.exists()
    assert git(repo, "show", "refs/swarm-pin/odd:a.txt").strip() == "dirty odd"


def test_missing_scratch_path_costs_no_landing_proof(env):
    """A declared scratch path that no longer exists is skipped before proving its producer, so stale briefs spawn no git."""
    root, repo, e = env
    asked, prove = [], e.landed_proof
    e.landed_proof = lambda repo, branch, base, status_file=None: (asked.append(branch), prove(repo, branch, base))[1]
    missing = root / "out" / "gone-scratch"
    (root / "done" / "p1.md").write_text(f"cwd: {repo}\nlane: any\nscratch: {missing}\nx\n")
    clean.tidy({}, dry=True, conf=CONF, env=e)
    assert "lane/p1-swarm" not in asked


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


def test_tidy_candidates_include_a_merged_archived_lane(env):
    root, repo, e = env
    w = wt(root, repo, "arch", merged=True)
    tip = git(w, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "-d", "refs/heads/lane/arch-swarm")
    git(repo, "update-ref", "refs/archive/lane/arch-swarm", tip)

    got = clean._tidy_candidates(str(repo), "main", env=e)

    assert got["lane/arch-swarm"] == tip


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


def test_kept_worktree_is_not_sized_only_removed_ones_are(env):
    root, repo, e = env
    keep = wt(root, repo, "keep", merged=True, when=time.time() - 120)
    gone = wt(root, repo, "gone", merged=True)
    calls, du = [], e.du
    e.du = lambda p: (calls.append(str(p)), du(p))[1]
    clean.tidy({}, dry=True, conf=CONF, env=e)
    assert str(gone) in calls and str(keep) not in calls


def test_run_tmp_is_shared_with_child_processes(_run_tmp):
    assert tempfile.gettempdir() == _run_tmp
    assert all(os.environ[k] == _run_tmp for k in ("TMPDIR", "TEMP", "TMP"))
    child = subprocess.check_output([sys.executable, "-c", "import tempfile; print(tempfile.mkdtemp())"], text=True)
    assert pathlib.Path(child.strip()).parent == pathlib.Path(_run_tmp)
    assert not (pathlib.Path(_run_tmp) / ".git").exists()


def test_tidy_never_sweeps_the_host_tmp(env):
    """The autouse conftest fixture points clean.TMP at a per-test dir; a real-/tmp sentinel must survive a non-dry tidy."""
    root, repo, e = env
    assert os.path.realpath(clean.TMP) != os.path.realpath("/tmp")
    sentinel = pathlib.Path("/tmp") / f"fx-job-testiso-{os.getpid()}.log"
    sentinel.write_text("host file\n")
    old = time.time() - 2 * 86400
    os.utime(sentinel, (old, old))
    try:
        clean.tidy({}, dry=False, conf=CONF, env=e)
        assert sentinel.exists(), "tidy swept the host's real /tmp"
    finally:
        sentinel.unlink(missing_ok=True)


def test_tmp_sweep_leaves_what_it_did_not_create_unless_listed(env, monkeypatch, tmp_path):
    root, _, e = env
    tmp = tmp_path / "tmp"; tmp.mkdir()
    monkeypatch.setattr(clean, "TMP", os.path.realpath(tmp))
    logged = []; e.log_line = lambda *a: logged.append(" ".join(a))
    def old_dir(name, mode=0o755):
        d = tmp / name; d.mkdir(); d.chmod(mode); (d / "notes.txt").write_text("x"); age(d, time.time() - 9 * 86400); return d
    foreign = [old_dir("tmpab12cd34", 0o700), old_dir("job-thesis"), old_dir("sync-photos"), old_dir("opencode"), old_dir("work-1.res"), old_dir("feed-me")]
    (tmp / "tmpempty000").mkdir(mode=0o700); age(tmp / "tmpempty000", time.time() - 9 * 86400)
    own = [old_dir(n) for n in ("swarm-ask-1", ".spawn-t1-ab", "snap-12-ab")]
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert all((p / "notes.txt").exists() for p in foreign) and (tmp / "tmpempty000").exists()
    assert not any(p.exists() for p in own)
    assert all(any(str(p) in line for line in logged) for p in own), "every removed path is in the log"
    clean.tidy({}, dry=False, conf={**CONF, "tmp_globs": ["job-*", "sync-*/other.txt"]}, env=e)
    assert [p.name for p in foreign if not p.exists()] == ["job-thesis"], "a listed pattern, and its inner file, decide"


def test_disk_guard_needs_both_a_small_share_and_little_space(env, monkeypatch):
    from types import SimpleNamespace
    from swarm.core import history
    root, _, e = env
    size = lambda total, free: monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(total=total * clean.GIB, free=free * clean.GIB, used=0))
    size(4000, 200)
    assert history.disk_hold(root) == "" and not clean._tidy_pressure(clean.tidy_conf({}), e)[2]
    size(200, 10)
    assert "tidy.min_free_gb 20" in history.disk_hold(root) and clean._tidy_pressure(clean.tidy_conf({}), e)[2]
    monkeypatch.setattr(history._config, "_parsed", lambda p: {})
    assert "held: disk has 10 GB free" in history.saved_work_disk(root)
    size(20, 10)
    assert history.disk_hold(root) == "", "half of a small disk is free"


LISTED = {**CONF, "tmp_dirs": ["opencode"], "tmp_globs": [
    "fx-job-*", "fx-one-*", "work-*.res", "work-*.err", "uv-*.lock", "job-*", "abc-*", "bg[0-9]*", "testguard-*", "tmp*", "cancel-*/STATUS.tsv", "feed-*/pricing.json",
    "feed-*/feed.xml", "com.google.Chrome.*/SingletonCookie", ".com.google.Chrome.??????", "portfolio-*.lock", "sync-*/T.md", "sync-*/frontend"]}


def test_tidy_tmp_sweep_removes_only_old_owned_unopen_matched_entries(env, monkeypatch, tmp_path):
    root, repo, e = env
    tmp = tmp_path / "tmp"; tmp.mkdir()
    monkeypatch.setattr(clean, "TMP", os.path.realpath(tmp))
    now = time.time(); old = now - 2 * 86400
    def put(p, when, text="x"):
        p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text); os.utime(p, (when, when)); return p
    gone_files = [put(tmp / n, old) for n in (
        "fx-job-a.log", "fx-one-a.base", "work-a.res", "work-a.err", "uv-a.lock",
        "job-abc-0123456789abcdef.log", "job-x-0123456789abcdef", "abc-0123456789abcdef.patch",
        "abc-0123456789abcdef-1-0123abcd.err", "bg1798248462123456", "swarm-ask-x",
        "boxrefs-x", "snap-1-x", "sw-check-base-x", "campaign-plan-x", "testguard-x", ".spawn-x-y")]
    young = put(tmp / "fx-job-young.log", now - 3600)
    unmatched = put(tmp / "mystery.log", old)
    claude = put(tmp / "claude-old", old)
    target = put(tmp / "target", old)
    link = tmp / "fx-job-link"; link.symlink_to(target); os.utime(link, (old, old), follow_symlinks=False)
    openp = put(tmp / "fx-job-open.log", old)
    fh = open(openp)
    held_lock = put(tmp / "uv-held.lock", old)
    lfh = open(held_lock)
    old_dir_young_file = put(tmp / "job-young-0123456789abcdef" / "x", now - 3600)
    os.utime(old_dir_young_file.parent, (old, old))
    young_dir_old_file = put(tmp / "swarm-old" / "x", old)
    os.utime(young_dir_old_file.parent, (now, now))
    oc = tmp / "opencode"; oc.mkdir()
    oc_old = put(oc / "rvb-old" / "x", now - 4 * 86400); os.utime(oc / "rvb-old", (now - 4 * 86400,) * 2); oc_old = oc / "rvb-old"
    oc_young = put(oc / "new", now - 2 * 86400)
    oc_claude = put(oc / "claude-x", old)
    try:
        line = clean.tidy({}, dry=True, conf=LISTED, env=e)
        tsv = (root / "out" / "tidy-dry.tsv").read_text()
        assert all(str(p) + "\ttmp swarm leftover\t" in tsv for p in gone_files + [young_dir_old_file.parent])
        assert str(oc_old) + "\topencode tmp old\t" in tsv
        assert "(0.00 GB)" not in line
        clean.tidy({}, dry=False, conf=LISTED, env=e)
        assert all(not p.exists() for p in gone_files) and not oc_old.exists() and not young_dir_old_file.parent.exists()
        assert young.exists() and unmatched.exists() and claude.exists() and link.is_symlink() and target.exists()
        assert openp.exists() and held_lock.exists() and oc_young.exists() and oc_claude.exists()
        assert old_dir_young_file.exists() and old_dir_young_file.parent.exists()
    finally:
        fh.close(); lfh.close()
    clean.tidy({}, dry=False, conf=LISTED, env=e)
    assert not openp.exists() and not held_lock.exists()


def test_tmp_sweep_checks_the_inner_file_of_a_listed_pattern(env, monkeypatch, tmp_path):
    root, repo, e = env
    tmp = tmp_path / "tmp"; tmp.mkdir()
    monkeypatch.setattr(clean, "TMP", os.path.realpath(tmp))
    now = time.time(); old = now - 2 * 86400
    def put(p, when, text="x"):
        p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text); os.utime(p, (when, when)); return p
    def tree(name, files, when=old):
        d = tmp / name; d.mkdir(exist_ok=True)
        for f in files: put(d / f, when)
        age(d, when); return d
    gone = [
        tree("cancel-00p7iaph", ["STATUS.tsv", "done/x", "live/STOP"]),
        tree("feed-01VWCR", ["pricing.json"]),
        tree("com.google.Chrome.00tukm", ["SingletonCookie", "SingletonSocket"]),
        put(tmp / ".com.google.Chrome.00sU49", old),
        put(tmp / "portfolio-price-cache-00586d1912811a2d8045.lock", old, ""),
        tree("sync-0AnasJ", ["T.md"]),
        tree("sync-all-0CbNJf", ["scripts/x", "data/x", "frontend/x"]),
        tree("feed-race-04EQL0", ["feed.xml", "pricing-0.json"]),
    ]
    chrome = tree("com.google.Chrome.dangling", [])
    (chrome / "SingletonCookie").symlink_to("missing")
    age(chrome, old)
    gone.append(chrome)
    kept = {  # look-alikes: the name or the inner file does not match, or too young
        "feed-00zHY4": tree("feed-00zHY4", []),
        "feed-new": tree("feed-new", ["pricing.json"], when=now - 3600),
        "com.google.Chrome.dl": tree("com.google.Chrome.dl", ["component.bin"]),
        ".com.google.Chrome.short12": put(tmp / ".com.google.Chrome.short12", old),
        "sync-look": tree("sync-look", ["notes.md"]),
        "cancel-notes.txt": put(tmp / "cancel-notes.txt", old),
        "portfolio-price-cache.json": put(tmp / "portfolio-price-cache.json", old),
        "claude-tmp": tree("claude-tmp", ["routing.json", "STATUS.tsv"]),
    }
    kept["sync-linked"] = tree("sync-linked", ["T.md", ".git"])
    clean.tidy({}, dry=True, conf=LISTED, env=e)
    rows = dict(l.split("\t")[:2] for l in (root / "out" / "tidy-dry.tsv").read_text().splitlines()[1:])
    assert all(rows.get(str(p)) == "tmp swarm leftover" for p in gone)
    assert sum(r == "tmp swarm leftover" for r in rows.values()) == len(gone)
    assert rows[str(kept["feed-new"])] == "tmp recent" and rows[str(kept["sync-linked"])] == "tmp linked worktree"
    clean.tidy({}, dry=False, conf=LISTED, env=e)
    assert not any(p.exists() for p in gone)
    assert all(p.exists() for p in kept.values())


def test_idle_sweep_takes_old_scratch_and_keeps_work_that_exists_only_there(env, monkeypatch, tmp_path):
    root, repo, e = env
    tmp = tmp_path / "tmp"; tmp.mkdir()
    monkeypatch.setattr(clean, "TMP", os.path.realpath(tmp))
    old = time.time() - 9 * 86400
    def put(rel, when=old):
        f = tmp / rel; f.parent.mkdir(parents=True, exist_ok=True); f.write_text("x"); return f
    pad = f"claude-{os.getuid()}/s/123/scratchpad"
    put("checkout/a"); put("future/a"); put("young/a"); put(f"{pad}/shots/a"); put("node-compile-cache/a"); put("held/a")
    git(tmp, "clone", "-q", str(repo), str(tmp / "cloned"))
    git(tmp, "clone", "-q", str(repo), str(tmp / "committed"))
    (tmp / "committed" / "new").write_text("only here")
    git(tmp / "committed", "add", "new"); git(tmp / "committed", "commit", "-qm", "only here")
    git(repo, "worktree", "add", "-q", "--detach", str(tmp / pad / "wt"))
    age(tmp, old)
    put("young/b", time.time())
    put(f"{pad}/wt/uncommitted", time.time())
    os.utime(tmp / "future" / "a", (old + 3650 * 86400,) * 2)
    fh = open(tmp / "held" / "a")
    try:
        clean.tidy({}, dry=False, conf=CONF, env=e)
        assert (tmp / "checkout").exists(), "off by default"
        clean.tidy({}, dry=False, conf={**CONF, "idle_tmp_days": 3}, env=e)
    finally:
        fh.close()
    gone = ["checkout", "future", "cloned", f"{pad}/shots"]
    assert [p for p in gone if (tmp / p).exists()] == []
    kept = ["young", "committed", "held", "node-compile-cache", f"{pad}/wt"]
    assert [p for p in kept if not (tmp / p).exists()] == []


def test_tmp_private_and_empty_guards(env, monkeypatch, tmp_path):
    root, _, e = env
    tmp = tmp_path / "sweep"
    tmp.mkdir()
    monkeypatch.setattr(clean, "TMP", str(tmp))
    old = time.time() - 4 * 86400

    def make(name, file="plan.json"):
        d = tmp / name
        d.mkdir(mode=0o700)
        if file:
            (d / file).parent.mkdir(exist_ok=True)
            (d / file).touch()
        age(d, old)
        return d

    ok = make("tmp0a_cdefg")
    local = make("tmp00000001")
    git(local, "init", "-q")
    age(local, old)
    remote = make("tmp00000002", "repo/a")
    git(remote / "repo", "init", "-q")
    git(remote / "repo", "remote", "add", "upstream", "../elsewhere")
    age(remote, old)
    linked = make("tmp00000003", ".git")
    nested = make("tmp00000004", "repo/.git")
    large = make("tmp00000005")
    with (large / "plan.json").open("wb") as f:
        f.truncate(50 * 1024 * 1024 + 1)
    age(large, old)
    shared = make("tmp00000006")
    shared.chmod(0o750)
    recent = make("tmp00000007", "sub/file")
    os.utime(recent / "sub/file", (old + 2 * 86400,) * 2)
    opened = make("tmp00000008")
    named = make("tmp00000009")
    e.live_texts = [f"consumes: {named}/plan.json"]
    wrong = make("tmp0000000A")
    race = make("feed-race-empty", None)
    held = make("feed-held", None)
    foreign = make("tmp00000010")
    lstat, rmdir = os.lstat, os.rmdir

    def fake_stat(p, *args, **kwargs):
        st = lstat(p, *args, **kwargs)
        if p != str(foreign): return st
        fields = list(st)
        fields[4] += 1
        return os.stat_result(fields)

    def raced(p, *args, **kwargs):
        if p == str(race): (race / "new").touch()
        return rmdir(p, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_stat)
    monkeypatch.setattr(os, "rmdir", raced)
    expected = {ok: "tmp mkdtemp", local: "tmp mkdtemp", remote: "tmp git remote",
                linked: "tmp linked worktree", nested: "tmp linked worktree", large: "tmp over 50 MB",
                shared: "tmp no writer signature", recent: "tmp recent", opened: "tmp open",
                named: "tmp live brief", wrong: None, race: "tmp empty", held: "tmp open"}
    fd = os.open(held, os.O_RDONLY)
    try:
        with (opened / "plan.json").open():
            clean.tidy({}, dry=True, conf={**CONF, "tmp_globs": ["tmp" + "[a-z0-9_]" * 8, "feed-*"]}, env=e)
            rows = dict(l.split("\t")[:2] for l in (root / "out/tidy-dry.tsv").read_text().splitlines()[1:])
            assert str(foreign) not in rows
            assert {p: rows.get(str(p)) for p in expected} == expected
            clean.tidy({}, dry=False, conf={**CONF, "tmp_globs": ["tmp" + "[a-z0-9_]" * 8, "feed-*"]}, env=e)
    finally:
        os.close(fd)
    assert not ok.exists() and not local.exists()
    assert foreign.exists() and (race / "new").exists()
    assert all(p.exists() for p in expected if p not in (ok, local))


def old_brief(root, where, name, text, days=40, when=None):
    p = root / where / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    t = time.time() - days * 86400 if when is None else when
    os.utime(p, (t, t))
    return p, t


def read_brief_archive(root, month, name):
    arc = root / "archive" / "briefs" / month / name
    assert arc.is_file(), arc
    assert stat.S_IMODE(arc.stat().st_mode) == 0o600
    with gzip.open(arc, "rt") as fh:
        return fh.read()


def test_old_brief_in_done_is_archived_then_removed(env):
    root, repo, e = env
    b, t = old_brief(root, "done", "c1.md", "brief text\n", when=time.mktime((2025, 3, 15, 0, 0, 0, 0, 0, -1)))
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert not b.exists()
    assert read_brief_archive(root, "2025-03", "c1.md.gz") == "brief text\n"
    assert not list((root / "archive" / "briefs" / "2025-03").glob(".*.tmp"))


def test_a_young_brief_is_kept_untouched(env):
    root, repo, e = env
    b, t = old_brief(root, "taken", "young.md", "keep\n", days=10)
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert b.exists() and b.read_text() == "keep\n"
    assert not (root / "archive").exists()


def test_name_clash_between_done_and_taken_gets_a_numeric_suffix(env):
    root, repo, e = env
    d, _ = old_brief(root, "done", "a.md", "done text\n")
    k, _ = old_brief(root, "taken", "a.md", "taken text\n")
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert not d.exists() and not k.exists()
    month = time.strftime("%Y-%m", time.gmtime(time.time() - 40 * 86400))
    names = sorted(p.name for p in (root / "archive" / "briefs" / month).glob("*.md.gz"))
    assert len(names) == 2 and set(names) == {"a.md.gz", "a-1.md.gz"}
    texts = {read_brief_archive(root, month, n) for n in names}
    assert texts == {"done text\n", "taken text\n"}


def test_dry_run_archives_nothing_and_keeps_the_brief(env):
    root, repo, e = env
    b, _ = old_brief(root, "done", "dry.md", "dry text\n")
    clean.tidy({}, dry=True, conf=CONF, env=e)
    assert b.exists() and not (root / "archive").exists()
    clean.tidy({}, dry=False, conf=CONF, env=e)
    month = time.strftime("%Y-%m", time.gmtime(time.time() - 40 * 86400))
    assert not b.exists() and read_brief_archive(root, month, "dry.md.gz") == "dry text\n"


def test_a_failed_archive_keeps_the_brief(env, monkeypatch):
    root, repo, e = env
    b, _ = old_brief(root, "done", "fail.md", "fail text\n")
    monkeypatch.setattr(clean, "_brief_archive", lambda *a: None)
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert b.exists() and b.read_text() == "fail text\n"
    assert not (root / "archive").exists()


def test_symlinks_and_other_files_are_removed_without_archiving(env):
    root, repo, e = env
    t = time.time() - 40 * 86400
    target = root / "taken" / "target.txt"
    target.write_text("x"); os.utime(target, (t, t))
    link = root / "done" / "link.md"
    link.symlink_to(target); os.utime(link, (t, t), follow_symlinks=False)
    plain = root / "done" / "plain.log"
    plain.write_text("y"); os.utime(plain, (t, t))
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert not link.exists() and not plain.exists() and not (root / "archive").exists()


def test_tidy_worktrees_under_includes_land_children(tmp_path):
    work = tmp_path / "work"
    (work / "land" / "a").mkdir(parents=True)
    (work / "b").mkdir()
    (work / "file").write_text("x")
    assert {p.name for p in clean._tidy_worktrees_under(work)} == {"a", "b"}


def test_tidy_scratch_index_maps_declared_paths(tmp_path):
    p = str(tmp_path / "scratch")
    by_path, prod = clean._tidy_scratch_index({"b1": {"decls": [("scratch", p)]}, "b2": {"decls": [("consumes", p)]}})
    assert by_path[p] == {("b1", "scratch"), ("b2", "consumes")}
    assert prod[p] == {"b1"}


def test_tidy_landed_proof_calls_the_landed_proof_hook(tmp_path):
    """The tidy landed proof goes through env.landed_proof, the hook rename that hid queue.proof."""
    seen = {}

    class E:
        root = tmp_path

        @staticmethod
        def status_file(r):
            return tmp_path / "STATUS.tsv"

        def landed_proof(self, repo, branch, base, status_file=None):
            seen["call"] = (repo, branch, base, status_file)
            return (True, "hook")

    ok, how = clean._landed_proof(tmp_path, "lane/x", base="main", env=E())
    assert (ok, how) == (True, "hook")
    assert seen["call"][3] == tmp_path / "STATUS.tsv"


def test_tidy_worktree_git_reads_are_memoized_per_pass(env):
    """One pass reuses one worktree's read-only git answers: a second lookup of the same tree adds no rev-list count."""
    root, repo, e = env
    wt(root, repo, "m", merged=True)
    calls = []
    orig = e.gq

    def counting(d, *a):
        calls.append(a)
        return orig(d, *a)

    e.gq = counting
    cache = {}
    c = {"cwds": [], "cmds": [], "procs": [], "stems": [], "texts": []}
    clean.tidy_committed("m", {}, c, {}, e, cache=cache)
    first = sum(1 for a in calls if a[:2] == ("rev-list", "--count"))
    assert first >= 1
    calls.clear()
    clean.tidy_committed("m", {}, c, {}, e, cache=cache)
    again = sum(1 for a in calls if a[:2] == ("rev-list", "--count"))
    assert again == 0


def test_a_proven_branch_re_proves_when_the_base_head_moves(env):
    root, repo, e = env
    wt(root, repo, "job", merged=True)
    asked, prove = [], e.landed_proof
    e.landed_proof = lambda repo, branch, base, status_file=None: (asked.append(branch), prove(repo, branch, base))[1]
    sweep = lambda: (asked.clear(), clean.tidy_reconcile({}, [str(repo)], False, e)[1], list(asked))[1:]
    assert "lane/job-swarm" in sweep()[0]
    assert sweep() == ({"main", "lane/job-swarm"}, [])   # proven once: the same heads re-prove nothing
    commit(repo, "base moves", time.time())
    got = sweep()
    assert "lane/job-swarm" in got[1], "a moved base head must re-prove the cached positive"


def test_git_fast_reads_worktree_metadata_without_shape_commands(env):
    root, repo, e = env
    w = wt(root, repo, "fastmeta", merged=True)
    calls, orig = [], e.gq
    def counting(d, *a):
        calls.append(a)
        return orig(d, *a)
    e.gq = counting
    info = clean.tidy_wt(w, env=e)
    assert info["repo"] == str(repo) and info["branch"] == "lane/fastmeta-swarm"
    assert info["head"] == info["ref_sha"] == git(w, "rev-parse", "HEAD").strip()
    shape = [a for a in calls if a in (("symbolic-ref", "-q", "--short", "HEAD"), ("rev-parse", "HEAD"), ("rev-parse", "--show-toplevel"), ("rev-parse", "--absolute-git-dir"), ("rev-parse", "--path-format=absolute", "--git-common-dir"))]
    assert shape == []


def test_a_stale_gitfile_is_not_treated_as_a_live_worktree(env):
    root, repo, e = env
    w = wt(root, repo, "stalegit", merged=True)
    line = pathlib.Path(w, ".git").read_text().strip()
    shutil.rmtree(line.split("gitdir: ", 1)[1])
    assert clean.tidy_wt(w, env=e) is None


def test_ahead_and_commit_time_fact_cache_reprove_moved_heads(env):
    root, repo, e = env
    w = wt(root, repo, "factmove", merged=False)
    calls, orig = [], e.gq
    def counting(d, *a):
        calls.append(a)
        return orig(d, *a)
    e.gq = counting
    first = clean.tidy_wt(w, env=e)
    assert first["ahead"] == 1
    assert clean._wt_ct(None, w, e, first["head"]) > 0
    assert len([a for a in calls if a[:3] == ("log", "-1", "--format=%ct")]) == 1
    calls.clear()
    assert clean._wt_ct(None, w, e, first["head"]) > 0
    assert not [a for a in calls if a[:3] == ("log", "-1", "--format=%ct")], "an unchanged commit uses the cached commit time"
    again = clean.tidy_wt(w, env=e)
    assert again["ahead"] == first["ahead"]
    assert not [a for a in calls if a[:2] == ("rev-list", "--count")], "unchanged branch and base heads use the cached count"
    commit(w, "branch moves", time.time())
    moved = clean.tidy_wt(w, env=e)
    assert moved["ahead"] == 2
    assert len([a for a in calls if a[:2] == ("rev-list", "--count")]) == 1, "a moved branch head re-proves the count"
    calls.clear()
    commit(repo, "base moves", time.time())
    rebased = clean.tidy_wt(w, env=e)
    assert len([a for a in calls if a[:2] == ("rev-list", "--count")]) == 1, "a moved base head re-proves the count"
    assert rebased["ahead"] == 2


def test_a_recent_worktree_that_must_stay_costs_no_status_scan(env):
    """A non-dry sweep knows a tree younger than the grace period stays whether clean or dirty, so it does not scan it."""
    root, repo, e = env
    w = wt(root, repo, "recentskip", merged=True, when=time.time())
    calls, orig = [], e.gq
    def counting(d, *a):
        calls.append(a)
        return orig(d, *a)
    e.gq = counting
    clean.tidy({}, dry=False, conf=CONF, env=e)
    assert w.exists()
    assert not [a for a in calls if a and a[0] == "status"]


def test_tidy_gate_reads_disk_pressure_once(env, monkeypatch):
    """The not-due/load gate shares one disk-pressure read instead of one per check."""
    root, repo, e = env
    calls = []
    orig = clean._tidy_pressure

    def counting(conf, env=None):
        calls.append(1)
        return orig(conf, env)

    monkeypatch.setattr(clean, "_tidy_pressure", counting)
    st = {"swept": time.time() - 7200}
    clean.tidy(st, dry=False, conf=CONF, env=e)
    assert len(calls) == 1   # the gate read is the sweep's pressure read too


def test_own_recent_tmp_tree_does_not_descend(tmp_path, monkeypatch):
    """A swarm-owned tree with a recent direct entry is already known recent: deep contents cannot change that verdict."""
    d = tmp_path / "swarm-check-recent"
    deep = d / "deep" / "nested"
    deep.mkdir(parents=True)
    (deep / "old").write_text("old")
    (d / "recent").write_text("new")
    now = time.time()
    old = now - 3 * 86400
    age(deep, old)
    os.utime(d / "deep", (old, old))
    os.utime(d / "recent", (now, now))
    os.utime(d, (old, old))
    seen, orig = [], os.scandir

    def counting(path):
        seen.append(os.fspath(path))
        return orig(path)

    monkeypatch.setattr(os, "scandir", counting)
    got = tmp_scan.inspect_entry(str(d), os.lstat(d), "own", now - 86400)
    assert got == ("tmp recent", None, 0)
    assert seen == [str(d)]


def test_tidy_picked_fact_cache_reuses_exact_heads(env):
    root, repo, e = env
    w = wt(root, repo, "pickedcache", merged=False)
    info = clean.tidy_wt(w, env=e)
    cache = {("basehead", info["repo"], info["base"]): git(repo, "rev-parse", "main").strip()}
    key = clean._picked_fact_key(info, cache)
    assert key
    calls, orig = [], e.gq

    def counting(d, *a):
        calls.append(a)
        return orig(d, *a)

    e.gq = counting
    assert clean.tidy_picked(w, "main", e, fact_key=key) is False
    assert [a for a in calls if a[0] in ("rev-list", "cherry")]
    calls.clear()
    assert clean.tidy_picked(w, "main", e, fact_key=key) is False
    assert not [a for a in calls if a[0] in ("rev-list", "cherry")], "the same immutable base and worktree heads re-prove nothing"


def test_tidy_reap_keeps_a_merged_worktree_a_queued_brief_names(env):
    """A review queued with cwd at a landhost worktree must not lose it when that branch merges (its review then failed cwd_missing)."""
    root, repo, e = env
    w = wt(root, repo, "landhost-x", merged=True)
    q = root / "queue" / "rv-landhost-x.md"
    q.write_text(f"cwd: {w}\nlane: any\n\nReview the frozen diff.\n")
    assert clean.tidy_reap(repo, ["lane/landhost-x-swarm"], root=root, env=e) == []
    assert w.exists()
    q.unlink()
    assert clean.tidy_reap(repo, ["lane/landhost-x-swarm"], root=root, env=e)
    assert not w.exists()


def test_tidy_reap_asks_gather_for_no_queue_briefs(tmp_path):
    """Per merge, tidy_reap reads only the taken briefs: gather is asked for no queue brief text."""
    root, repo, env = make_clean_env(tmp_path)
    (root / "queue" / "q1.md").write_text("x")
    asked, gather = [], env.gather
    env.gather = lambda r=None, read_briefs=True: asked.append(read_briefs) or gather(r, read_briefs=read_briefs)
    clean.tidy_reap(repo, ["lane/none-swarm"], root=root, env=env)
    assert asked == [False]
