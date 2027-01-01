"""boxes/job and boxes/devin: the box job machinery and the Devin provider, no real box.

The job's generated commands run in local bash against a fake backend; the flat
``sandbox`` module's patches (functions, SNAP_CACHE, SNAP_LOCKS) reach the moved
code, and the Devin provider is exercised with a local drs substitute.
"""
import gzip
import io
import json
import os
import pathlib
import subprocess
import sys
import tarfile
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from swarm.boxes import devin, job
from swarm.core import brief


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _repo_with_worktree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "lane/job-swarm", str(wt), "main")
    return repo, wt


class FakeBox:
    """Runs the commands job.run_job builds in local bash; records uploads. No provider, no network."""

    MAX_IN = None

    def __init__(self):
        self.uploads = {}

    def put(self, did, path, data):
        pathlib.Path(path).write_bytes(data if isinstance(data, bytes) else data.read_bytes())
        self.uploads[path.rsplit(".", 1)[-1]] = pathlib.Path(path).read_bytes()
        return True

    def get(self, did, path):
        return b""

    def drs(self, did, cmd, timeout=60, env=None):
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout


def test_devin_put_and_get_roundtrip(tmp_path):
    def local_drs(did, cmd, timeout=300, tries=3):
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout

    orig = devin.drs
    devin.drs = local_drs
    try:
        data = bytes(range(256)) * 4
        p = str(tmp_path / "blob")
        assert devin.put("d", p, data) and devin.get("d", p) == data
    finally:
        devin.drs = orig


# --- job: brief helpers, snapshots, run_job and returned branches ------------

def test_named_branches_and_review_revs():
    assert brief.named_branches("Review lane/target-swarm and lane/other-swarm, lane/target-swarm.") == ["lane/target-swarm", "lane/other-swarm"]
    assert brief.named_branches("git diff main...lane/a-1; git log main..lane/b.2..HEAD") == ["lane/a-1", "lane/b.2"]
    assert job.review_revs("commits BASE..TIP") == ["BASE", "TIP"]
    assert job.review_revs("commits a..b; commits b..c") == ["a", "b", "c"]


def test_prepare_makes_a_bundle_snapshot(tmp_path, monkeypatch):
    _, wt = _repo_with_worktree(tmp_path)
    backend = type("Backend", (), {"MAX_IN": None, "CACHE_MIN": 0})()
    s = job.prepare(str(wt), backend, branches=["main"])
    try:
        assert s["kind"] == "bundles" and s["tar"] and s["head"]
    finally:
        s["snap"].cleanup()


def test_box_run_uses_one_uv_cache_and_keeps_per_repo_caches(tmp_path):
    _, wt = _repo_with_worktree(tmp_path)
    cache = tmp_path / "cache"
    backend = FakeBox(); backend.CACHE = str(cache)
    keys = ["UV_CACHE_DIR", "UV_LINK_MODE", "PYTHONPYCACHEPREFIX", "RUFF_CACHE_DIR", "MYPY_CACHE_DIR", "npm_config_cache", "PYTEST_ADDOPTS"]
    probe = f"python3 -c 'import os,json; print(json.dumps({{k: os.environ.get(k) for k in {json.dumps(keys)}}}))'"
    rc, log, _, _ = job.run_job("box", "bc", str(wt), probe, "", 60, backend=backend)
    assert rc == 0, log
    env = json.loads(next(l for l in reversed(log.splitlines()) if l.startswith("{")))
    assert env["UV_CACHE_DIR"] == os.path.join(os.path.expanduser("~"), ".cache", "uv")
    assert env["UV_LINK_MODE"] is None
    repo = f"{cache}/env/{job.repo_key(wt)}"
    assert env["PYTHONPYCACHEPREFIX"] == f"{repo}/pycache"
    assert env["RUFF_CACHE_DIR"] == f"{repo}/ruff"
    assert env["MYPY_CACHE_DIR"] == f"{repo}/mypy"
    assert env["npm_config_cache"] == f"{repo}/npm"
    assert f"-o cache_dir={repo}/pytest" in env["PYTEST_ADDOPTS"]
    assert all((pathlib.Path(repo) / n).is_dir() for n in ("pycache", "pytest", "ruff", "mypy", "npm"))


def test_run_job_returns_a_patch(tmp_path):
    _, wt = _repo_with_worktree(tmp_path)
    rc, log, patch, files = job.run_job("box", "bj", str(wt), "echo hi; echo two >> a.txt", "", 60, backend=FakeBox())
    assert rc == 0 and b"+two" in patch, (rc, log, patch)


def test_a_reused_box_clears_the_previous_jobs_results_before_the_run(tmp_path, monkeypatch):
    _, wt = _repo_with_worktree(tmp_path)
    class PooledBox(FakeBox):
        release = lambda self, did: None      # pooled box: _run_box_job skips its own cleanup
        def __init__(self):
            super().__init__(); self.drs_cmds, self.gets = [], []
        def drs(self, did, cmd, timeout=60, env=None):
            self.drs_cmds.append(cmd); return super().drs(did, cmd, timeout, env)
        def get(self, did, path):
            self.gets.append(path); return pathlib.Path(path).read_bytes()
    tin = f"reuse-{os.getpid()}-{time.time_ns():x}"
    real_boot = job._boot
    monkeypatch.setattr(job, "_boot", lambda b, did, tid, *a, **kw: real_boot(b, did, tin, *a, **kw))
    box, paths = PooledBox(), [f"{job.TMP}/{tin}.{x}" for x in ("patch", "files.tgz", "both.tar")]
    try:
        rc1, log1, patch1, _ = job.run_job("box", "bj", str(wt), "head -c 70000 /dev/urandom > big.bin; echo one >> a.txt", "big.bin", 60, backend=box)
        assert rc1 == 0 and b"+one" in patch1, (rc1, log1, patch1)
        assert all(pathlib.Path(p).exists() for p in paths), "the pooled box kept the first job's result files"
        n1, gets1 = len(box.drs_cmds), list(box.gets)
        assert gets1 == [f"{job.TMP}/{tin}.both.tar"], "patch and files still come back in one archive get"
        check = " && ".join(f"test ! -e {p}" for p in paths)
        rc2, log2, patch2, _ = job.run_job("box", "bj", str(wt), f"{check} && echo two >> a.txt", "", 60, backend=box)
        assert rc2 == 0 and b"+two" in patch2, (rc2, log2, patch2)
        assert len(box.drs_cmds) - n1 == n1, "clearing adds no remote call: each run makes the same calls"
        assert not box.gets[1:], "a small result still rides the readback call without a get"
    finally:
        for p in paths: pathlib.Path(p).unlink(missing_ok=True)
        subprocess.run(["rm", "-rf", f"{job.TMP}/job-{tin}", *[f"{job.TMP}/{tin}.{x}" for x in ("err", "base", "log", "res")]], check=False)


def test_snapshot_cache_evicts_stale_bundles_and_temps_but_no_lock(tmp_path):
    _, wt = _repo_with_worktree(tmp_path)
    backend = type("Backend", (), {"MAX_IN": None, "CACHE_MIN": 0})()
    s = job.prepare(str(wt), backend, branches=["main"])
    try:
        cache = job.SNAP_CACHE
        old, lock = [cache / "dead-1.bundle", cache / ".dead.tmp"], cache / "other.lock"   # another repo may hold its lock now
        for p in (*old, lock):
            p.write_text(""); os.utime(p, (time.time() - 4 * 86400,) * 2)
        job.prepare(str(wt), backend, branches=["main"])["snap"].cleanup()
        assert not any(p.exists() for p in old), old
        assert lock.exists()
    finally:
        s["snap"].cleanup()


def test_bundle_snapshot_handles_a_branch_behind_or_diverged_from_main(tmp_path, monkeypatch):
    repo, wt = _repo_with_worktree(tmp_path)
    _git(wt, "checkout", "-q", "-b", "lane/old")
    (wt / "old.txt").write_text("old\n")
    _git(wt, "add", "-A"); _git(wt, "commit", "-qm", "old")
    _git(wt, "checkout", "-q", "lane/job-swarm")
    for i in range(55):
        (repo / "main.txt").write_text(f"{i}\n")
        _git(repo, "add", "-A"); _git(repo, "commit", "-qm", f"main {i}")
    backend = type("Backend", (), {"MAX_IN": None, "CACHE_MIN": 0})()
    s = job.prepare(str(wt), backend, branches=["main", "lane/old"])
    try:
        assert s["kind"] == "bundles", "behind HEAD and diverged lane/old must not fall back to a full pack"
        assert s["bundles"]["depth"] >= 56 and s["bundles"]["delta"]
        assert "refs/heads/lane/old" in s["bundles"]["delta_refs"]
    finally:
        s["snap"].cleanup()
    rc, log, patch, files = job.run_job("box", "bj", str(wt), "echo hi; echo two >> a.txt", "", 60, backend=FakeBox(), branches=["main", "lane/old"])
    assert rc == 0 and b"+two" in patch, (rc, log, patch)


def test_a_moved_main_reuses_the_cached_base_and_the_box_gets_the_new_main(tmp_path, monkeypatch):
    repo, wt = _repo_with_worktree(tmp_path)
    def commit(d, name, text):
        (d / name).write_text(text); _git(d, "add", "-A"); _git(d, "commit", "-qm", name)
    (repo / "big.bin").write_bytes(os.urandom(200_000)); _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "big")
    _git(repo, "branch", "lane/early")
    for i in range(60): commit(repo, "main.txt", f"{i}\n")
    backend = type("Backend", (), {"MAX_IN": None, "CACHE_MIN": 0})()
    job.prepare(str(wt), backend, branches=["main"])["snap"].cleanup()
    first = list((tmp_path / "cache").glob("*.bundle"))
    _git(repo, "checkout", "-q", "lane/early"); commit(repo, "early.txt", "e\n"); _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge early", "lane/early")   # forks off further back than 50 commits
    commit(repo, "new.txt", "new\n")
    for where in (wt, repo):   # a job behind main, and one at main's new tip
        rc, log, patch, _ = job.run_job("box", "bj", str(where), "git show main:new.txt main:early.txt; echo two >> a.txt", "", 60, backend=FakeBox(), branches=["main"])
        assert rc == 0 and b"+two" in patch and "new\ne\n" in (log if isinstance(log, str) else log.decode()), (rc, log, patch)
    assert list((tmp_path / "cache").glob("*.bundle")) == first and len(first) == 1, "main moved, the base was not packed again"


def test_the_cached_base_is_matched_by_branch_name(tmp_path):
    repo, _ = _repo_with_worktree(tmp_path)
    backend = type("Backend", (), {"MAX_IN": None, "CACHE_MIN": 0})()
    def commit(): (repo / "a.txt").write_text((repo / "a.txt").read_text() + "more\n"); _git(repo, "commit", "-qam", "more")
    def box_main():
        job.prepare(str(repo), backend, branches=["main"])["snap"].cleanup()
        rc, log, _, _ = job.run_job("box", "bj", str(repo), "git rev-parse main; git show HEAD:a.txt | wc -l; echo x >> a.txt", "", 60, backend=FakeBox(), branches=["main"])
        assert rc == 0, log
        return log if isinstance(log, str) else log.decode()
    _git(repo, "checkout", "-q", "-b", "master"); commit(); _git(repo, "checkout", "-q", "main")
    box_main(); _git(repo, "merge", "-q", "--ff-only", "master")   # main moves to a tip the base holds as master
    assert _git(repo, "rev-parse", "main") in box_main()
    _git(repo, "branch", "-D", "master")
    commit()   # the cached base now names a branch the repo no longer has
    assert _git(repo, "rev-parse", "main") in box_main()


def test_branch_names_with_shell_characters_are_quoted_in_box_commands(tmp_path):
    repo, wt = _repo_with_worktree(tmp_path)
    marker = tmp_path / "injected"
    evil = f"lane/x;touch>{marker}"
    _git(repo, "branch", evil, "main")
    backend = type("Backend", (), {"MAX_IN": None, "CACHE_MIN": 0})()
    s = job.prepare(str(wt), backend, branches=["main", evil])
    try:
        job._boot(FakeBox(), "box", "t1", str(wt), "true", "", (), ["main", evil], True, s, None, lambda name: None, lambda did: None)
    finally:
        s["snap"].cleanup()
    assert not marker.exists(), "a branch name ran shell code on the box"

def test_prepare_logs_the_bundle_failure_and_falls_back(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(job.secrets, "_KEYS", {"env:TOKEN": "supersecret-value"})
    def boom(*a, **k):
        raise RuntimeError("bad endpoint supersecret-value\nsecond line")
    monkeypatch.setattr(job, "_bundles", boom)
    _, wt = _repo_with_worktree(tmp_path)
    backend = type("Backend", (), {"MAX_IN": None, "CACHE_MIN": 0})()
    s = job.prepare(str(wt), backend, branches=["main"])
    try:
        err = capsys.readouterr().err
        lines = [line for line in err.splitlines() if line.strip()]
        assert s["kind"] == "full"
        assert len(lines) == 1 and "bundle snapshot failed, full pack fallback: RuntimeError: bad endpoint [redacted] second line" in lines[0]
        assert "supersecret-value" not in err
    finally:
        s["snap"].cleanup()


def _tar_gz(*members, junk=b""):
    """A tar.gz of (name, bytes) files and (name, link target) symlinks, with junk bytes in front."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for name, what in members:
            m = tarfile.TarInfo(name)
            if isinstance(what, str): m.type, m.linkname = tarfile.SYMTYPE, what; tf.addfile(m)
            else: m.size = len(what); tf.addfile(m, io.BytesIO(what))
    return gzip.compress(junk + raw.getvalue())


def test_a_box_archive_that_cannot_be_read_to_its_end_is_refused():
    from swarm.boxes import outputs
    key = "longsecretvalue12345"
    assert outputs._tar_has_secret(_tar_gz(("report.txt", key.encode())), [key])
    assert outputs._tar_has_secret(_tar_gz(("report.txt", key.encode()), junk=b"x" * 512), [key])
    assert outputs._tar_has_secret(_tar_gz(("link", "/" + key)), [key])
    assert not outputs._tar_has_secret(_tar_gz(("report.txt", b"clean")), [key])


def test_box_files_unpack_without_links_or_paths_that_leave(tmp_path):
    from swarm.boxes import outputs
    dest = tmp_path / "out"
    outputs.extract_files(_tar_gz(("sub/report.txt", b"ok"), ("host", "/etc/hostname"), ("../escape.txt", b"no")), dest)
    assert (dest / "sub" / "report.txt").read_bytes() == b"ok"
    assert not os.path.lexists(dest / "host") and not (tmp_path / "escape.txt").exists()


def test_run_job_hands_the_box_the_routing_config(tmp_path):
    _, wt = _repo_with_worktree(tmp_path)
    cfg = b'{"lanes": {}, "kinds": {}, "repos": {"workspace": "/tmp", "public": [], "safe": [], "private": [], "shared_dirs": []}, "quota": {}, "schedule": {"total": 1}, "marker": "from-host"}'
    cmd = (f'PYTHONPATH={ROOT / "src"} python3 -c \'import os; from swarm.core.config import load; '
               f'p=os.environ["SWARM_ROUTING"]; assert p.startswith("{job.TMP}/rjc-") and p.endswith(".routing"); print(load()["marker"])\'')
    rc, log, _, _ = job.run_job("box", "rjc", str(wt), cmd, "", 60, backend=FakeBox(), routing_cfg=cfg)
    assert rc == 0 and "from-host" in log, (rc, log)
    assert not list(pathlib.Path(job.TMP).glob("rjc-*.routing"))


def test_park_refs_stores_a_moved_branch(tmp_path):
    repo, wt = _repo_with_worktree(tmp_path)
    _git(wt, "checkout", "-q", "-b", "lane/thing")
    (wt / "t").write_text("t\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "thing")
    tip = _git(wt, "rev-parse", "HEAD")
    _git(wt, "checkout", "-q", "lane/job-swarm")
    kept, lost, moves = job.park_refs(str(repo), "bj", {"moved": {"lane/thing": (None, tip)}})
    assert kept == [f"lane/thing@{tip[:12]}"] and not lost and moves["lane/thing"][1] == tip
    assert _git(repo, "rev-parse", "refs/swarm-box/bj/lane/thing") == tip


def test_promote_refs_moves_an_unchecked_out_branch(tmp_path):
    from swarm.boxes import job as sandbox  # wires job.rebase (the flat entry passes the host rebase module in)
    repo, _ = _repo_with_worktree(tmp_path)
    main = _git(repo, "rev-parse", "main")
    _git(repo, "branch", "lane/old", "main")
    tip = _git(repo, "commit-tree", "-p", main, "-m", "box", _git(repo, "rev-parse", "main^{tree}"))
    done, left = job.promote_refs(str(repo), "bj", {"lane/old": (main, tip)}, "lane/job-swarm")
    assert done == ["lane/old"] and left == [] and _git(repo, "rev-parse", "lane/old") == tip


def test_adopt_own_moves_the_job_branch(tmp_path):
    from swarm.boxes import job as sandbox  # wires job.rebase
    repo, wt = _repo_with_worktree(tmp_path)
    head = _git(wt, "rev-parse", "HEAD")
    _git(wt, "checkout", "-q", "-b", "lane/own")
    for name in ("o1", "o2"):
        (wt / name).write_text(name + "\n")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-qm", name)
    tip = _git(wt, "rev-parse", "HEAD")
    _git(wt, "checkout", "-q", "lane/job-swarm")
    got = {"own": {"tip": tip}, "excl": [head]}
    assert job.adopt_own(str(wt), "bj", got) is True and _git(wt, "rev-parse", "HEAD") == tip


def test_sandbox_once_forwards_branches(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["agent37"], "run_timeout_s": 60})
    from swarm.app import runner
    run = runner()
    from swarm.boxes import agent37, offload
    repo, wt = _repo_with_worktree(tmp_path)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: "box-1")
    monkeypatch.setattr(agent37, "release", lambda did: None)
    monkeypatch.setattr(agent37, "delete", lambda did: None)
    monkeypatch.setattr(run.sandbox_a37, "watch", lambda *a, **k: None)
    seen = {}

    def fake_prepare(tree_dir, backend, paths, carried, branches, **kw):
        seen["prepare"] = list(branches)
        return {"snap": type("S", (), {"cleanup": lambda self: None})()}

    def fake_run_job(did, jid, tree_dir, cmd, collect="", timeout=60, paths="", backend=None, branches=(), **kw):
        seen["run_job"], seen["routing_cfg"] = list(branches), kw.get("routing_cfg"); limits.append(timeout)
        return 0, "", "", b""

    limits = []
    monkeypatch.setattr(offload.job, "prepare", fake_prepare)
    monkeypatch.setattr(offload.job, "run_job", fake_run_job)
    want = ["main", "lane/target-swarm"]
    state, _, _ = offload.sandbox_once(
        "plain", {"id": "rv-fwd", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true"}},
        (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "fwd.log", False,
        timeout=60, only=["agent37"], branches=want,
    )
    assert state == "ok" and seen == {"prepare": want, "run_job": want, "routing_cfg": offload.box_routing("plain")}
    for opts in ({}, {"timeout": "9000"}):   # a where: sandbox command: the brief's timeout: replaces sandbox.run_timeout_s
        offload.sandbox_once("plain", {"id": "rv-lim", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true", **opts}},
                             (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "lim.log", False, only=["agent37"])
    assert limits == [60, 60, 9000]


def test_sandbox_once_does_not_use_a_paused_agent37_pool(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    import time
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["agent37", "ssh"], "run_timeout_s": 60})
    from swarm.app import runner
    run = runner()
    from swarm.boxes import agent37, offload
    repo, wt = _repo_with_worktree(tmp_path)
    monkeypatch.setitem(st.load("swarm.core.pools").paused, "agent37", time.time() + 300)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "box_type", lambda *a, **k: "vm")
    monkeypatch.setattr(agent37, "create", lambda *a, **k: pytest.fail("paused agent37 pool was used"))
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda tree: True)
    monkeypatch.setattr(run, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(run.claim, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(run.sandbox_ssh, "take_slot", lambda: False)
    with pytest.raises(RuntimeError, match="no sandbox provider|no free slot"):
        offload.sandbox_once(
            "plain", {"id": "pause-1", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true"}},
            (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "pause.log", False,
            timeout=60, branches=(),
        )


def test_a_restart_drain_never_starts_a_sandbox_the_next_runner_cannot_adopt(swarm_stack, tmp_path, monkeypatch):
    """Agent37 records are adopted after a restart; a Devin sandbox job is not, so a restart wait uses no other provider."""
    from conftest import lane
    st = swarm_stack({"plain": lane(tool="devin")}, agent37={"pool_max": 1}, sandbox={"provider": ["agent37", "devin"], "run_timeout_s": 60, "host_repo": "x/y"})
    from swarm.app import runner
    run = runner()  # noqa: F401 (wires offload._run)
    from swarm.boxes import agent37, devin, offload
    repo, wt = _repo_with_worktree(tmp_path)
    (st.root / "DRAIN").write_text("restart\n")
    monkeypatch.setattr(agent37, "available", lambda: False)
    monkeypatch.setattr(offload, "devin_ok", lambda *a, **k: True)
    monkeypatch.setattr(devin, "pick", lambda *a, **k: pytest.fail("devin sandbox started during a restart drain"))
    with pytest.raises(RuntimeError, match="agent37 unavailable|no sandbox provider|no free slot"):
        offload.sandbox_once(
            "plain", {"id": "drain-devin-1", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true"}},
            (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "drain-devin.log", False,
            timeout=60, branches=(),
        )


LOCAL_PROVIDER = '''
import contextlib, pathlib, subprocess

EVENTS = []
PRIVATE = True

def available(): return True

@contextlib.contextmanager
def open(job):
    EVENTS.append(("open", job.lane, job.task["id"]))
    try: yield "here"
    finally: EVENTS.append(("closed", "here"))

def drs(did, cmd, timeout, env=None):
    r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout

def put(did, path, data):
    pathlib.Path(path).write_bytes(data if isinstance(data, bytes) else data.read_bytes()); return True

def get(did, path): return pathlib.Path(path).read_bytes()
'''


def test_a_provider_file_from_the_configured_folder_runs_a_job(swarm_stack, tmp_path):
    from conftest import lane
    mine = tmp_path / "my-boxes"; mine.mkdir()
    (mine / "here.py").write_text(LOCAL_PROVIDER)
    (mine / "half.py").write_text("def available(): return True\n")
    st = swarm_stack({"plain": lane()}, sandbox={"provider": ["half", "here"], "provider_dir": str(mine), "run_timeout_s": 60})
    st.load("run")
    from swarm.boxes import offload, providers
    repo, wt = _repo_with_worktree(tmp_path)
    def go(**kw):
        return offload.sandbox_once("plain", {"id": "own-1", "cwd": str(wt), "brief": "x\n", "opts": {"run": "echo two >> a.txt"}},
                                    (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "own.log", False, timeout=60, **kw)
    state, _, _ = go()
    assert state == "ok" and (wt / "a.txt").read_text() == "base\ntwo\n"
    assert providers.load()[0]["here"].backend.EVENTS == [("open", "plain", "own-1"), ("closed", "here")]
    assert offload.box_available() and offload.box_slot_free("plain"), "jobs moved off this host may use it too"
    with pytest.raises(RuntimeError, match="half: AttributeError.*nowhere: no such provider file"): go(only=["half", "nowhere"])


def test_an_ssh_only_brief_never_reaches_agent37_during_a_restart_drain(swarm_stack, tmp_path, monkeypatch):
    """ssh_only means it never spills onto a billed box: with the SSH box away it waits in the queue."""
    from conftest import lane
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["agent37", "ssh"], "run_timeout_s": 60})
    from swarm.app import runner
    run = runner()  # noqa: F401 (wires offload._run)
    from swarm.boxes import agent37, offload
    repo, wt = _repo_with_worktree(tmp_path)
    (st.root / "DRAIN").write_text("restart\n")
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(run.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(run, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(run.claim, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(offload, "ssh_open", lambda: False)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: pytest.fail("an ssh_only brief reached Agent37 during a restart drain"))
    with pytest.raises(Exception):
        offload.sandbox_once(
            "plain", {"id": "sp-drain-1", "cwd": str(wt), "brief": "x\n", "opts": {"ssh_only": True, "run": "true"}},
            (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "sp-drain.log", False,
            timeout=60, branches=(),
        )


def test_an_ssh_only_brief_starts_on_the_ssh_box_while_a_restart_waits(swarm_stack, tmp_path, monkeypatch):
    """The next runner takes an SSH-box job over, so a waiting restart does not idle that box."""
    from conftest import lane
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"], "run_timeout_s": 60})
    from swarm.app import runner
    run = runner()
    from swarm.boxes import agent37, offload
    repo, wt = _repo_with_worktree(tmp_path)
    (st.root / "DRAIN").write_text("restart\n")
    did = "job1.0123456789abcdef.job"
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(run.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "take_slot", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "release_slot", lambda: None)
    monkeypatch.setattr(run.sandbox_ssh, "create", lambda *a, **k: did)
    monkeypatch.setattr(run.sandbox_ssh, "cleanup", lambda d: None)
    monkeypatch.setattr(run, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(run.claim, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(offload.job, "prepare", lambda *a, **k: {"snap": type("S", (), {"cleanup": lambda self: None})()})
    ran = []
    def fake_run(did_, tid, tree_dir, cmd, collect="", timeout=60, paths="", backend=None, branches=(), **kw):
        ran.append(backend); (kw.get("before_run") or (lambda: None))(); return 0, "ok\n", b"", b""
    monkeypatch.setattr(offload.job, "run_job", fake_run)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: pytest.fail("an ssh_only brief reached Agent37"))
    assert run.ssh_open() is True
    state, _, _ = offload.sandbox_once(
        "plain", {"id": "sp-old-drain-1", "cwd": str(wt), "brief": "x\n", "opts": {"ssh_only": True, "run": "true"}},
        (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "sp-old-drain.log", False,
        timeout=60, branches=(),
    )
    assert state == "ok" and ran == [run.sandbox_ssh], (state, ran)


def _own_commit_box(swarm_stack, tmp_path, monkeypatch, cmd, jid="fx-job", with_task=False):
    from conftest import lane
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["agent37"], "run_timeout_s": 60})
    r = st.load("run")
    from swarm.boxes import agent37
    repo, wt = _repo_with_worktree(tmp_path)
    class Box(FakeBox):
        def put(self, did, path, data):
            pathlib.Path(path).write_bytes(pathlib.Path(data).read_bytes() if isinstance(data, (str, pathlib.Path)) else data)
            return True
        def get(self, did, path):
            f = pathlib.Path(path); return f.read_bytes() if f.exists() else b""
        def drs(self, did, cmd, *a, bg=None, **kw):
            return super().drs(did, cmd, *a, **kw)
    b = Box()
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: "box-1")
    monkeypatch.setattr(agent37, "release", lambda did: None)
    monkeypatch.setattr(agent37, "delete", lambda did: None)
    monkeypatch.setattr(agent37, "put", b.put)
    monkeypatch.setattr(agent37, "KEY_FILE", str(tmp_path / "oc-key"))   # the fake box writes on this machine
    monkeypatch.setattr(agent37, "get", b.get)
    monkeypatch.setattr(agent37, "drs", b.drs)
    monkeypatch.setattr(agent37, "MAX_IN", None, raising=False)
    monkeypatch.setattr(agent37, "opencode_cmd", lambda *a, **k: cmd)
    monkeypatch.setattr(agent37, "manifest_boot", lambda w: "true")
    monkeypatch.setattr(agent37, "kinds", lambda c: [])
    monkeypatch.setattr(agent37, "BOOTS", {})
    monkeypatch.setattr(r.sandbox_a37, "watch", lambda *a, **k: None)
    monkeypatch.setattr(r, "api_key", lambda *a, **k: "testkey")
    monkeypatch.setattr(r.pools, "api_key", lambda *a, **k: "testkey")
    monkeypatch.setattr(r, "paused", {})
    monkeypatch.setattr(r, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r, "host_file_brief", lambda *a, **k: False)
    r.BOX_FAILS.clear()
    base = _git(wt, "rev-parse", "HEAD")
    task = {"id": jid, "cwd": str(wt), "brief": "Fix a.txt and commit.\n", "opts": {"run": cmd}, "start": base}
    out = r.offload("plain", task, (str(repo), str(wt), "lane/job-swarm", base), task["brief"], 60)
    result = (out, wt, (pathlib.Path(r.OUT) / f"{jid}.plain.log").read_text(), pathlib.Path(r.OUT))
    return (*result, task) if with_task else result


def test_offload_keeps_a_commit_made_on_the_jobs_own_branch(swarm_stack, tmp_path, monkeypatch):
    out, wt, log, outdir = _own_commit_box(swarm_stack, tmp_path, monkeypatch, "git checkout -qb own-work && echo two >> a.txt && git add a.txt && git commit -qm own-work && git rev-parse HEAD")
    sha = next(l.strip() for l in log.splitlines() if len(l.strip()) == 40 and all(c in "0123456789abcdef" for c in l.strip()))
    assert out[0] == "ok" and "commits=1" in out[1], out
    assert (wt / "a.txt").read_text() == "base\ntwo\n" and _git(wt, "rev-parse", "HEAD") == sha
    rec = json.loads((outdir / "fx-job.plain.json").read_text())
    assert rec["group_id"] == "" and rec["setup_s"] >= 0, rec


def test_rv_offload_keeps_a_commit_made_on_the_jobs_own_branch(swarm_stack, tmp_path, monkeypatch):
    out, wt, log, _outdir = _own_commit_box(swarm_stack, tmp_path, monkeypatch, "git checkout -qb own-work && echo two >> a.txt && git add a.txt && git commit -qm own-work && git rev-parse HEAD", jid="rv-job")
    sha = next(l.strip() for l in log.splitlines() if len(l.strip()) == 40 and all(c in "0123456789abcdef" for c in l.strip()))
    assert out[0] == "ok" and "commits=1" in out[1], out
    assert (wt / "a.txt").read_text() == "base\ntwo\n" and _git(wt, "rev-parse", "HEAD") == sha


def test_rv_offload_parks_but_never_moves_host_lane_branches(swarm_stack, tmp_path, monkeypatch):
    out, wt, log, _outdir, task = _own_commit_box(swarm_stack, tmp_path, monkeypatch, "git checkout -qb lane/other-swarm && echo x >> a.txt && git add a.txt && git commit -qm other && git checkout -q - && git checkout -qb own-work && echo two >> a.txt && git add a.txt && git commit -qm own-work && git rev-parse HEAD", jid="rv-job", with_task=True)
    assert out[0] == "ok", out
    assert "lane/other-swarm@" in log
    assert task.get("box_refs") and not task.get("box_moves"), task


def test_offload_keeps_a_detached_commit(swarm_stack, tmp_path, monkeypatch):
    out, wt, log, _outdir = _own_commit_box(swarm_stack, tmp_path, monkeypatch, "git checkout -q --detach && echo two >> a.txt && git add a.txt && git commit -qm det-work && git rev-parse HEAD")
    sha = next(l.strip() for l in log.splitlines() if len(l.strip()) == 40 and all(c in "0123456789abcdef" for c in l.strip()))
    assert out[0] == "ok" and "commits=1" in out[1], out
    assert (wt / "a.txt").read_text() == "base\ntwo\n" and _git(wt, "rev-parse", "HEAD") == sha


def test_run_group_boots_once_and_keeps_each_briefs_work_separate(tmp_path, monkeypatch):
    repo, wt = _repo_with_worktree(tmp_path)
    (wt / ".gitignore").write_text("debug.log\n")
    _git(wt, "add", ".gitignore")
    _git(wt, "commit", "-qm", "ignore debug log")
    boots = {"n": 0}
    real_boot = job._boot

    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    monkeypatch.setattr(job, "_boot", counting_boot)
    jobs = [
        {"id": "bj-one", "branch": "lane/bj-one-swarm", "cmd": "echo one > one.txt; echo debug > debug.log; echo VERDICT-one"},
        {"id": "bj-two", "branch": "lane/bj-two-swarm", "cmd": "test ! -e one.txt && test ! -e debug.log && echo two > two.txt; echo VERDICT-two"},
    ]
    refs = {}
    rc, log, patch, files, results = job.run_group("box", "bj", str(wt), jobs, 60, backend=FakeBox(), lane_refs=refs)

    assert boots["n"] == 1 and rc == 0 and len(results) == 2
    assert [r["branch"] for r in results] == ["lane/bj-one-swarm", "lane/bj-two-swarm"]
    assert b"one.txt" in results[0]["patch"] and b"+one" in results[0]["patch"]
    assert b"two.txt" in results[1]["patch"] and b"+two" in results[1]["patch"]
    assert b"one.txt" not in results[1]["patch"], "the second brief starts from the same clean boot, not the first brief's work"
    assert "VERDICT-one" in results[0]["log"] and "VERDICT-two" in results[1]["log"]


def test_resumed_group_restores_shared_inputs_for_remaining_members(tmp_path, monkeypatch):
    import hashlib, shutil
    repo, wt = _repo_with_worktree(tmp_path)
    top = _git(repo, "rev-parse", "--show-toplevel")
    seed = tmp_path / "shared" / "seed.txt"; seed.parent.mkdir(); seed.write_text("seed\n")
    key = hashlib.sha1(str(top).encode()).hexdigest()[:12]
    root = pathlib.Path(job.TMP) / "swarm-shared" / key
    restored = []

    def restore_cmd(k):
        restored.append(k)
        dst = root / str(seed).lstrip("/"); dst.parent.mkdir(parents=True, exist_ok=True); dst.write_text(seed.read_text())
        return "echo '<<<ok>>>'"

    monkeypatch.setattr(job, "_restore_shared_cmd", restore_cmd)
    monkeypatch.setattr(job, "stage_shared_inputs", lambda *a, **k: pytest.fail("a resumed group must not re-upload shared inputs"))
    from swarm.core import pools
    monkeypatch.setattr(pools, "R", {"repos": {"shared_inputs": {top: [str(seed)]}}})

    class Box(FakeBox):
        release = lambda self, did: None

    head = _git(wt, "rev-parse", "HEAD")
    st = dict(tid="bj-prev", w=str(wt), branch="lane/job-swarm", head=head, history=False, before=None, installed="", base=head)
    attach = {"run": st, "group": {"id": "bj", "current": "bj-one", "order": ["bj-one", "bj-two", "bj"]}}
    jobs = [{"id": "bj-two", "branch": "lane/bj-two-swarm", "cmd": f"echo two=$(cat $SWARM_SHARED{seed})"},
            {"id": "bj", "branch": "lane/bj-swarm", "cmd": f"echo main=$(cat $SWARM_SHARED{seed})"}]
    try:
        rc, _log, _patch, _files, results = job.run_group("box", "bj", str(wt), jobs, 60, backend=Box(), attach=attach)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    assert rc == 0, results
    assert restored == [key, key], "the resumed group restores the boot's shared snapshot before each member"
    assert "two=seed" in results[0]["log"] and "main=seed" in results[1]["log"], results


def test_grouped_member_longer_than_the_agent37_attach_limit_keeps_a_detached_record(tmp_path, monkeypatch):
    repo, wt = _repo_with_worktree(tmp_path)
    calls = []

    class A37Box(FakeBox):
        __name__ = "swarm.boxes.agent37"
        release = lambda self, did: None

        def drs(self, did, cmd, timeout=60, env=None, bg=None):
            calls.append((timeout, bool(bg)))
            return super().drs(did, cmd, timeout=timeout, env=env)

    monkeypatch.setattr(job.settings, "get", lambda k, default=None: 60 if k == "sandbox.run_timeout_s" else default)
    head = _git(wt, "rev-parse", "HEAD")
    st = dict(tid="bj-prev", w=str(wt), branch="lane/job-swarm", head=head, history=False, before=None, installed="", base=head)
    attach = {"run": st, "group": {"id": "bj", "current": "bj-one", "order": ["bj-one", "bj-two", "bj"]}}
    starts = []

    def on_start(st_, mid): starts.append((mid, st_["bg"]))

    jobs = [{"id": "bj-two", "branch": "lane/bj-two-swarm", "cmd": "echo two", "timeout": "900"},
            {"id": "bj", "branch": "lane/bj-swarm", "cmd": "echo main"}]
    rc, _log, _patch, _files, results = job.run_group("box", "bj", str(wt), jobs, 60, backend=A37Box(), attach=attach, on_start=on_start)
    assert rc == 0 and [m for m, _ in starts] == ["bj-two"], starts
    assert [c for c in calls if c[1]] == [(900, True)] and (60, False) in calls, calls


class HangBox(FakeBox):
    """drs that never gets a named member's job to run: it answers 124 before anything executes."""

    def drs(self, did, cmd, timeout=60, env=None):
        if getattr(self, "hang_branch", "") in cmd and "T0=$(date +%s)" in cmd:
            return 124, "124"
        return super().drs(did, cmd, timeout=timeout, env=env)


class SlowBox(FakeBox):
    """drs that lets the job start and kills it at its timeout, like the box does."""

    def drs(self, did, cmd, timeout=60, env=None):
        try:
            return super().drs(did, cmd, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return 124, "124"


def test_grouped_job_that_times_out_before_its_reset_returns_no_patch_files_or_refs(tmp_path, monkeypatch):
    repo, wt = _repo_with_worktree(tmp_path)
    boots = {"n": 0}
    real_boot = job._boot

    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    monkeypatch.setattr(job, "_boot", counting_boot)
    jobs = [
        {"id": "bj-one", "branch": "lane/bj-one-swarm", "cmd": "echo one > one.txt; echo VERDICT-one"},
        {"id": "bj-two", "branch": "lane/bj-two-swarm", "cmd": "echo two > two.txt; echo VERDICT-two"},
    ]
    box = HangBox(); box.hang_branch = "lane/bj-two-swarm"
    rc, log, patch, files, results = job.run_group("box", "bj", str(wt), jobs, 60, backend=box)

    assert boots["n"] == 1
    hung = results[1]
    assert hung["rc"] == 124 and hung["log"] == "", (hung["rc"], hung["log"][:200])
    assert hung["patch"] == b"" and hung["files"] == b"", "a job that never reset must not read the previous job's work back"
    assert not hung["refs"], hung["refs"]
    assert b"one.txt" not in hung["patch"] and b"two.txt" not in hung["patch"]
    assert b"one.txt" in results[0]["patch"], "the job that did run keeps its own work"


def test_a_grouped_job_cannot_fake_the_reset_marker_of_the_next_one(tmp_path):
    repo, wt = _repo_with_worktree(tmp_path)
    fake = f'echo one > one.txt; for f in {job.TMP}/bj-*-0*.base; do for n in 1 2; do cp "$f" "$(echo "$f" | sed -E "s/-0(-[0-9a-f]+)?[.]base$/-$n\\1.base/")"; cp "$f" "$(echo "$f" | sed -E "s/-0(-[0-9a-f]+)?[.]base$/-$n.base/")"; done; done'
    jobs = [{"id": "bj-one", "branch": "lane/bj-one-swarm", "cmd": fake},
            {"id": "bj-two", "branch": "lane/bj-two-swarm", "cmd": "echo two > two.txt"}]
    box = HangBox(); box.hang_branch = "lane/bj-two-swarm"
    hung = job.run_group("box", "bj", str(wt), jobs, 60, backend=box)[4][1]
    assert hung["rc"] == 124 and hung["patch"] == b"", hung["patch"][:200]


def test_grouped_job_that_times_out_after_its_reset_keeps_its_own_partial_patch(tmp_path, monkeypatch):
    repo, wt = _repo_with_worktree(tmp_path)
    jobs = [
        {"id": "bj-one", "branch": "lane/bj-one-swarm", "cmd": "echo one > one.txt; echo VERDICT-one"},
        {"id": "bj-two", "branch": "lane/bj-two-swarm", "cmd": "echo two > two.txt; echo PARTIAL-LOG; sleep 30", "timeout": "2"},
    ]
    rc, log, patch, files, results = job.run_group("box", "bj", str(wt), jobs, 60, backend=SlowBox())

    timed = results[1]
    assert timed["rc"] == 124
    assert "PARTIAL-LOG" in timed["log"], "a timed-out job keeps the log it wrote"
    assert b"two.txt" in timed["patch"] and b"+two" in timed["patch"], timed["patch"][:200]
    assert b"one.txt" not in timed["patch"], "its own reset ran: only this job's partial work comes back"


def test_grouped_job_that_ended_ok_keeps_its_work_when_the_reset_check_cannot_run(tmp_path):
    class BlipBox(FakeBox):
        def drs(self, did, cmd, timeout=60, env=None):
            if cmd.startswith(f"test -f {job.TMP}/"): raise RuntimeError("network blip")
            return super().drs(did, cmd, timeout=timeout, env=env)

    repo, wt = _repo_with_worktree(tmp_path)
    jobs = [{"id": "bj-one", "branch": "lane/bj-one-swarm", "cmd": "echo one > one.txt"},
            {"id": "bj-two", "branch": "lane/bj-two-swarm", "cmd": "echo two > two.txt"}]
    results = job.run_group("box", "bj", str(wt), jobs, 60, backend=BlipBox())[4]
    assert [r["rc"] for r in results] == [0, 0]
    assert b"one.txt" in results[0]["patch"] and b"two.txt" in results[1]["patch"]


# --- the flat module still drives the moved code -----------------------------


def _moved_branches(tmp_path, *names):
    """A host repo where each named branch has a ``new`` commit parked for promotion."""
    repo, wt = _repo_with_worktree(tmp_path)
    base = _git(repo, "rev-parse", "main")
    (wt / "a.txt").write_text("box work\n")
    _git(wt, "commit", "-qam", "box work")
    new = _git(wt, "rev-parse", "HEAD")
    for n in names:
        _git(repo, "branch", n, base)
    return repo, base, new


def test_promote_never_moves_a_checked_out_or_since_moved_branch(tmp_path):
    repo, base, new = _moved_branches(tmp_path, "lane/free", "lane/open", "lane/moved")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "open"), "lane/open")
    (tmp_path / "open" / "a.txt").write_text("uncommitted\n")
    other = _git(repo, "commit-tree", "-p", base, "-m", "someone else", base + "^{tree}")
    _git(repo, "update-ref", "refs/heads/lane/moved", other)
    for n in ("lane/free", "lane/open", "lane/moved"):
        _git(repo, "update-ref", job._parked("j1", n), new)

    done, left = job.promote_refs(str(repo), "j1", {n: (base, new) for n in ("lane/free", "lane/open", "lane/moved")}, "lane/job-swarm")

    assert done == ["lane/free"] and left == ["lane/open", "lane/moved"]
    assert _git(repo, "rev-parse", "lane/open") == base and _git(repo, "rev-parse", "lane/moved") == other
    assert (tmp_path / "open" / "a.txt").read_text() == "uncommitted\n"
    assert _git(repo, "rev-parse", job._parked("j1", "lane/open")) == new, "work that could not land stays parked"


def test_a_key_in_the_box_commits_never_reaches_a_host_ref(tmp_path):
    repo, base, new = _moved_branches(tmp_path, "lane/x")
    got = {"moved": {"lane/x": (base, new)}, "excl": [base]}
    with pytest.raises(RuntimeError, match="key in box result"):
        job.park_refs(str(repo), "j1", got, secrets=("box work",))
    assert _git(repo, "for-each-ref", "refs/swarm-box") == ""


def test_run_job_saves_scrubbed_transcript_and_missing_one_is_fine(tmp_path, monkeypatch):
    _, wt = _repo_with_worktree(tmp_path)
    monkeypatch.setattr(job.secrets, "_KEYS", {"env:TOKEN": "supersecret-value"})
    monkeypatch.setattr(job, "_collect_transcript", lambda *a: b'{"text":"supersecret-value"}')
    dest = tmp_path / "bj.session.json"
    rc, log, patch, files = job.run_job("box", "bj", str(wt), "true", "", 60, backend=FakeBox(), transcript=dest)
    assert rc == 0 and dest.is_file() and "supersecret-value" not in dest.read_text() and "[redacted]" in dest.read_text()
    monkeypatch.setattr(job, "_collect_transcript", lambda *a: None)
    missing = tmp_path / "missing.session.json"
    rc, log, patch, files = job.run_job("box", "bj", str(wt), "true", "", 60, backend=FakeBox(), transcript=missing)
    assert rc == 0 and not missing.exists()


def test_env_only_secret_is_scrubbed_from_log_and_rejected_in_files(swarm_stack, tmp_path, monkeypatch):
    import io, tarfile
    from conftest import lane
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["agent37"], "run_timeout_s": 60})
    from swarm.app import runner
    run = runner()
    from swarm.boxes import agent37, offload
    repo, wt = _repo_with_worktree(tmp_path)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: "box-1")
    monkeypatch.setattr(agent37, "release", lambda did: None)
    monkeypatch.setattr(agent37, "delete", lambda did: None)
    monkeypatch.setattr(run.sandbox_a37, "watch", lambda *a, **k: None)
    monkeypatch.setattr(offload.job, "prepare", lambda *a, **k: {"snap": type("S", (), {"cleanup": lambda self: None})()})
    secret = "CANARY-ENV-ONLY-903"
    out = {"text": f"leaked {secret}\n", "files": b""}

    def fake_run(did, jid, tree_dir, cmd, collect="", timeout=60, paths="", backend=None, branches=(), **kw):
        return 0, out["text"] + " step 1", b"", out["files"]
    monkeypatch.setattr(offload.job, "run_job", fake_run)
    tree = (str(repo), str(wt), "lane/job-swarm", "HEAD")
    log = st.root / "out" / "envlog.log"
    state, _, _ = offload.sandbox_once("plain", {"id": "envlog-1", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true", "env": {"TOKEN": secret, "CMD_ZDR": "1"}}},
                                       tree, log, False, timeout=60, only=["agent37"], branches=())
    assert state == "ok" and secret not in log.read_text() and "[redacted]" in log.read_text()
    assert "step 1" in log.read_text()

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = (secret + "\n").encode(); info = tarfile.TarInfo("collected/note.txt"); info.size = len(data); tf.addfile(info, io.BytesIO(data))
    out.update(text="ok\n", files=buf.getvalue())
    with pytest.raises(RuntimeError, match="key in box result"):
        offload.sandbox_once("plain", {"id": "envfile-1", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true", "env": {"TOKEN": secret}}},
                             tree, st.root / "out" / "envfile.log", False, timeout=60, only=["agent37"], branches=())
    assert not (st.root / "out" / "envfile-1.files").exists()


def test_lost_box_reply_does_not_rerun_the_job_on_another_provider(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"], "run_timeout_s": 60})
    from swarm.app import runner
    run = runner()
    from swarm.boxes import agent37, offload
    repo, wt = _repo_with_worktree(tmp_path)
    ssh_ok = {"v": True}; created = []
    did = "job1.0123456789abcdef.job"
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: ssh_ok["v"])
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda tree: True)
    monkeypatch.setattr(run.sandbox_ssh, "take_slot", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "release_slot", lambda: None)
    monkeypatch.setattr(run.sandbox_ssh, "create", lambda *a, **k: did)
    monkeypatch.setattr(run.sandbox_ssh, "cleanup", lambda d: None)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: created.append(a) or "a37-1")
    monkeypatch.setattr(agent37, "release", lambda d: None)
    monkeypatch.setattr(agent37, "delete", lambda d: None)
    monkeypatch.setattr(run.sandbox_a37, "watch", lambda *a, **k: None)
    monkeypatch.setattr(offload.job, "prepare", lambda *a, **k: {"snap": type("S", (), {"cleanup": lambda self: None})()})
    calls = []

    def lost(did, jid, tree_dir, cmd, collect="", timeout=60, paths="", backend=None, branches=(), **kw):
        calls.append(jid); (kw.get("before_run") or (lambda: None))(); ssh_ok["v"] = False
        raise RuntimeError("ssh box unreachable: reply lost")
    monkeypatch.setattr(offload.job, "run_job", lost)
    monkeypatch.setattr(run.recipient, "run_notice", lambda *a, **k: None)
    task = {"id": "lostreply-1", "cwd": str(wt), "brief": "x\n", "opts": {"where": "sandbox", "run": "true"}}
    got = run.sandbox_run("plain", task, (str(repo), str(wt), "lane/job-swarm", "HEAD"), str(wt))
    assert got and got[0] == "fail sandbox" and len(calls) == 1 and not created, (got, calls, created)
    assert task["no_retry"]   # the worker would otherwise queue it for another lane
    rec = json.loads((st.root / "out" / "lostreply-1.plain.json").read_text())
    assert rec["group_id"] == "" and rec["setup_s"] >= 0, rec


def test_snapshot_slot_lock_opens_another_users_read_only_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "SNAP_LOCKS", tmp_path)
    lock = tmp_path / ".swarm-snap-0.lock"
    lock.write_text(""); lock.chmod(0o444)
    try:
        slot = job._snap_slot(None, None)
        slot.close()
    finally:
        lock.chmod(0o644)


def test_heavy_work_triggers_the_offload(swarm_stack, tmp_path, monkeypatch):
    """req-verify-8: heavy work offloads to a sandbox; a broken heavy() leaves it on the host."""
    from conftest import lane
    st = swarm_stack({"free": lane(model="f/m", gateway="g")})
    r = st.load("run")
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    repo, wt = _repo_with_worktree(tmp_path)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    tree = (str(repo), str(wt), "lane/x-swarm", head)
    task = {"id": "fix-1", "cwd": str(wt), "brief": "Run the entire test suite and commit.\n", "opts": {}}
    assert r.offload_why("free", task, tree) == "big brief", "a whole-suite brief is heavy"
    task = {"id": "fix-2", "cwd": str(wt), "brief": "Fix tests/test_a.py and tests/test_b.py.\n", "opts": {}}
    assert r.offload_why("free", task, tree) == "big brief", "a brief naming two test files is heavy"
    task = {"id": "fix-3", "cwd": str(wt), "brief": "Fix a.txt and commit.\n", "opts": {}}
    assert r.offload_why("free", task, tree) not in ("big brief", "big repo", "long brief"), "light work is not heavy"


def test_a_box_brief_names_the_job_worktree_as_the_current_folder(tmp_path):
    from swarm.boxes import pins
    from swarm.core import gates
    tree = (str(tmp_path / "repo"), str(tmp_path / "repo/work/scan-1"), "lane/scan-1-swarm", "")
    line = gates.output_line(tree, str(tmp_path / "repo/reports/X.tsv"))
    assert f"{tree[1]}/reports/X.tsv" in line
    shown = pins.box_brief(line + f"\nRead {tree[1]}-retry/a.txt", [], tree[1])
    assert "job is ./reports/X.tsv" in shown and f"{tree[1]}-retry/a.txt" in shown and pins.box_brief(line, []) == line


def test_a_box_brief_names_host_home_paths_under_the_job_home_not_the_host_home(tmp_path):
    from swarm.boxes import pins
    home = tmp_path / "root"
    body = f"Read {home}/sib/notes.md and {home}/.config/crss/x.json, then fix it.\nTree {tmp_path}/other/a.txt stays."
    shown = pins.box_brief(body, [], str(tmp_path / "repo"), home=home)
    assert "~/sib/notes.md" in shown and "~/.config/crss/x.json" in shown and str(home) not in shown
    assert f"{tmp_path}/other/a.txt" in shown


def test_a_box_brief_names_root_paths_under_the_job_home(tmp_path):
    from swarm.boxes import pins
    body = "Read /root/sib/notes.md and /root/.config/crss/x.json, then fix it.\nTree %s/other/a.txt stays." % tmp_path
    shown = pins.box_brief(body, [], str(tmp_path / "repo"))
    assert "~/sib/notes.md" in shown and "~/.config/crss/x.json" in shown and "/root/" not in shown
    assert str(tmp_path / "other/a.txt") in shown


def test_env_only_secret_is_scrubbed_from_box_failure_notes(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"], "run_timeout_s": 60})
    from swarm.app import runner
    run = runner()
    from swarm.boxes import agent37, offload
    repo, wt = _repo_with_worktree(tmp_path)
    secret = "CANARY-ENV-NOTE-917"
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda tree: True)
    monkeypatch.setattr(run.sandbox_ssh, "take_slot", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "release_slot", lambda: None)
    monkeypatch.setattr(run.sandbox_ssh, "create", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ssh setup failed: " + secret)))
    monkeypatch.setattr(run.sandbox_ssh, "cleanup", lambda d: None)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: "box-1")
    monkeypatch.setattr(agent37, "release", lambda did: None)
    monkeypatch.setattr(agent37, "delete", lambda did: None)
    monkeypatch.setattr(run.sandbox_a37, "watch", lambda *a, **k: None)
    monkeypatch.setattr(offload.job, "prepare", lambda *a, **k: {"snap": type("S", (), {"cleanup": lambda self: None})()})
    monkeypatch.setattr(offload.job, "run_job", lambda *a, **k: (0, "ok\n", b"", b""))
    task = {"id": "envnote-1", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true", "env": {"TOKEN": secret}}}
    state, _, _ = offload.sandbox_once("plain", task, (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "envnote.log", False, timeout=60, only=["ssh", "agent37"], branches=())
    assert state == "ok", state
    assert secret not in (st.root / "STATUS.tsv").read_text(), "an env secret from a box error reached STATUS.tsv"


def test_a_commit_carries_the_configured_noreply_email(tmp_path, monkeypatch):
    from swarm.core import config, execute
    repo = tmp_path / "repo"; repo.mkdir()
    run = lambda *a, **k: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True, **k)
    run("init", "-q", "-b", "main")
    run("remote", "add", "origin", "https://github.com/owner/proj.git")
    run("config", "user.name", "Owner")
    run("config", "user.email", "private@example.com")
    (repo / "a.txt").write_text("base\n"); run("add", "-A")
    run("commit", "-qm", "base", env={**os.environ, "GIT_AUTHOR_EMAIL": "123+owner@users.noreply.github.com",
                                       "GIT_COMMITTER_EMAIL": "123+owner@users.noreply.github.com"})
    for i in range(3):   # another contributor's noreply address is more common in the log
        other = {"GIT_AUTHOR_EMAIL": "9+someone@users.noreply.github.com", "GIT_COMMITTER_EMAIL": "9+someone@users.noreply.github.com"}
        run("commit", "-q", "--allow-empty", "-m", f"theirs {i}", env={**os.environ, **other})
    (repo / "b.txt").write_text("work\n")
    monkeypatch.setattr(config, "_parsed", lambda *a, **k: {"git": {"commit_email": "123+owner@users.noreply.github.com"}})
    execute.commit_all(str(repo), {"brief": "make b"}, "sandbox result")
    out = run("log", "-1", "--format=%ae | %ce").stdout.strip()
    assert out == "123+owner@users.noreply.github.com | 123+owner@users.noreply.github.com", out


def test_named_lane_supplies_missing_test_to_intake_and_box(tmp_path, swarm_stack, monkeypatch):
    from conftest import lane
    from swarm.core.landing import state

    run = swarm_stack({"plain": lane()}).load("run")
    repo, wt = _repo_with_worktree(tmp_path)
    _git(repo, "checkout", "-qb", "lane/hold")
    (repo / "tests").mkdir()
    path = "tests/test_widget.py"
    (repo / path).write_text("from sibling\n")
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", "hold the test")
    _git(repo, "checkout", "-q", "main")

    brief = f"Merge lane/hold and run {path}."
    assert state.input_file_warnings(str(repo), brief) == []
    assert any(path in w for w in state.input_file_warnings(str(repo), f"Run {path}."))
    branches = run.box_branches(brief, str(wt))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "init.defaultBranch")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "main")
    cmd = f"git rev-parse --verify main && git show lane/hold:{path}"
    for paths, cap in (("", None), ("a.txt", None), ("", 100_000)):
        box = FakeBox()
        box.MAX_IN = cap
        rc, log, *_ = job.run_job("box", "bj", str(wt), cmd, "", 60, backend=box,
                                  branches=branches, paths=paths)
        assert rc == 0 and "from sibling" in log, (paths, cap, log)


def test_box_copy_ships_named_tags_remote_refs_and_short_commits(tmp_path, swarm_stack):
    from conftest import lane
    st = swarm_stack({"plain": lane()}); run = st.load("run")
    repo, wt = _repo_with_worktree(tmp_path)
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "side.txt").write_text("one\n"); _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "one")
    tagged = _git(repo, "rev-parse", "HEAD")
    (repo / "side.txt").write_text("two\n"); _git(repo, "commit", "-qam", "two")
    newer = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "-a", "v1.2", "-m", "release", tagged)
    _git(repo, "update-ref", "refs/remotes/origin/side", tagged)
    _git(repo, "checkout", "-q", "main")
    short = newer[:7]
    brief = f"Compare v1.2, origin/side and commit {short} with main.\n"
    branches = run.box_branches(brief, str(wt))
    assert {"main", "v1.2", "origin/side", short} <= set(branches), branches
    cmd = f"git rev-parse --verify 'v1.2^{{commit}}' >/dev/null && git rev-parse --verify 'origin/side^{{commit}}' >/dev/null && git rev-parse --verify '{short}^{{commit}}' >/dev/null && echo REFS-OK"
    rc, log, patch, files = job.run_job("box", "bj", str(wt), cmd, "", 60, backend=FakeBox(), branches=branches)
    assert rc == 0 and "REFS-OK" in log, (rc, log, branches)


def test_fallback_keeps_the_root_commit(tmp_path, monkeypatch):
    wt, _ = _repo_with_worktree(tmp_path)
    root = _git(wt, "rev-parse", "HEAD")
    for i in range(51):
        _git(wt, "commit", "--allow-empty", "-qm", str(i))
    def fail_bundle(*args):
        raise RuntimeError("force fallback")
    monkeypatch.setattr(job, "_bundles", fail_bundle)
    rc, log, *_ = job.run_job("box", "fallback", str(wt), f"git show {root}:a.txt", "", 60, backend=FakeBox())
    assert rc == 0 and "base" in log, log


def test_box_cache_sends_only_the_merge_delta(tmp_path):
    repo, wt = _repo_with_worktree(tmp_path)
    _git(repo, "commit", "--allow-empty", "-qm", "cached")
    base = _git(repo, "rev-parse", "HEAD")
    box = FakeBox()
    box.CACHE = str(tmp_path / "box-cache")
    job.run_job("box", "warm", str(repo), "true", "", 60, backend=box)
    box.uploads.clear()
    _git(wt, "commit", "--allow-empty", "-qm", "side")
    _git(repo, "merge", "--no-ff", "-qm", "merge", "lane/job-swarm")
    rc, log, *_ = job.run_job("box", "merged", str(repo), "git log --format=%s", "", 60, backend=box)
    assert rc == 0 and "side" in log and "base" in log
    assert set(box.uploads) == {"tgz"}
    assert b"-" + base.encode() in box.uploads["tgz"].split(b"\n\n", 1)[0]


@pytest.mark.parametrize("names, own", [(("w1", "w2"), False), (("w1",), True), (("w1",), False), (("wip@1",), True)])
def test_offload_parks_extra_branches(swarm_stack, tmp_path, monkeypatch, names, own):
    cmds = [f"git checkout -qb {n} && echo {n} >> a.txt && git commit -qam {n} && git checkout -q -" for n in names]
    if own:
        cmds.append("echo own >> a.txt && git commit -qam own")
    out, wt, log, _ = _own_commit_box(swarm_stack, tmp_path, monkeypatch, " && ".join(cmds))
    assert (wt / "a.txt").read_text() == ("base\nown\n" if own else "base\n")
    for n in names:
        ref = f"refs/swarm-box/fx-job/{n}"
        assert f"{n}@" in log
        assert _git(wt, "show", f"{ref}:a.txt") == f"base\n{n}"
    assert (out is not None) == own
