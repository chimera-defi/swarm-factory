"""boxes/job and boxes/devin: the box job machinery and the Devin provider, no real box.

The job's generated commands run in local bash against a fake backend; the flat
``sandbox`` module's patches (functions, SNAP_CACHE, SNAP_LOCKS) reach the moved
code, and the Devin provider is exercised with fake drs/pick/put/get.
"""
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from swarm.boxes import devin, job
from swarm.boxes.base import BoxSpec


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
        pathlib.Path(path).write_bytes(pathlib.Path(data).read_bytes())
        self.uploads[path.rsplit(".", 1)[-1]] = pathlib.Path(path).read_bytes()
        return True

    def get(self, did, path):
        return b""

    def drs(self, did, cmd, timeout=60, env=None):
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout


# --- Devin provider (the seven calls where the service has them) -------------

def test_devin_offers_the_seven_box_calls(tmp_path):
    p = devin.DevinProvider(tmp_path / "ids.txt", "host/repo")
    for name in ("create", "upload", "exec", "fetch", "delete", "list", "cost"):
        assert callable(getattr(p, name))


def test_devin_provider_wires_the_calls_it_has(monkeypatch, tmp_path):
    p = devin.DevinProvider(tmp_path / "ids.txt", "host/repo")
    monkeypatch.setattr(devin, "pick", lambda state, host_repo, fresh=False: "devin-1")
    info = p.create(BoxSpec(size="small", image="img", project="proj"))
    assert info.box_id == "devin-1" and info.provider == "devin" and info.project == "proj"

    seen = {}
    monkeypatch.setattr(devin, "put", lambda did, path, data: seen.update(did=did, path=path, data=data) or True)
    f = tmp_path / "src.bin"
    f.write_bytes(b"abc")
    p.upload("devin-1", str(f), "/tmp/x")
    assert seen == {"did": "devin-1", "path": "/tmp/x", "data": b"abc"}

    monkeypatch.setattr(devin, "drs", lambda did, cmd, timeout=300, tries=3: (3, "out"))
    res = p.exec("devin-1", ["echo", "a b"], timeout_s=5)
    assert res.rc == 3 and res.stdout == "out"

    monkeypatch.setattr(devin, "get", lambda did, path: b"payload")
    dst = tmp_path / "sub" / "o.bin"
    p.fetch("devin-1", "/tmp/x", str(dst))
    assert dst.read_bytes() == b"payload"


@pytest.mark.parametrize("method,args,match", [("delete", ("b",), "delete"), ("list", (), "list"), ("cost", ("b",), "cost")])
def test_devin_calls_the_service_lacks_raise_a_clear_error(method, args, match, tmp_path):
    p = devin.DevinProvider(tmp_path / "ids.txt", "host/repo")
    with pytest.raises(NotImplementedError, match=match):
        getattr(p, method)(*args)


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
    assert job.named_branches("Review lane/target-swarm and lane/other-swarm, lane/target-swarm.") == ["lane/target-swarm", "lane/other-swarm"]
    assert job.named_branches("git diff main...lane/a-1; git log main..lane/b.2..HEAD") == ["lane/a-1", "lane/b.2"]
    assert job.review_revs("commits BASE..TIP") == ["BASE", "TIP"]
    assert job.review_revs("commits a..b; commits b..c") == ["a", "b", "c"]


def test_prepare_makes_a_bundle_snapshot(tmp_path, monkeypatch):
    from swarm.boxes import job as sandbox
    monkeypatch.setattr(sandbox, "SNAP_CACHE", tmp_path / "cache")
    monkeypatch.setattr(sandbox, "SNAP_LOCKS", tmp_path)
    _, wt = _repo_with_worktree(tmp_path)
    backend = type("Backend", (), {"MAX_IN": None, "CACHE_MIN": 0})()
    s = job.prepare(str(wt), backend, branches=["main"])
    try:
        assert s["kind"] == "bundles" and s["tar"] and s["head"]
    finally:
        s["snap"].cleanup()


def test_run_job_returns_a_patch(tmp_path):
    _, wt = _repo_with_worktree(tmp_path)
    rc, log, patch, files = job.run_job("box", "bj", str(wt), "echo hi; echo two >> a.txt", "", 60, backend=FakeBox())
    assert rc == 0 and b"+two" in patch, (rc, log, patch)


def test_bundle_snapshot_handles_a_branch_behind_or_diverged_from_main(tmp_path, monkeypatch):
    from swarm.boxes import job as sandbox
    monkeypatch.setattr(sandbox, "SNAP_CACHE", tmp_path / "cache")
    monkeypatch.setattr(sandbox, "SNAP_LOCKS", tmp_path)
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


def test_prepare_logs_the_bundle_failure_and_falls_back(tmp_path, monkeypatch, capsys):
    from swarm.boxes import job as sandbox
    monkeypatch.setattr(sandbox, "SNAP_CACHE", tmp_path / "cache")
    monkeypatch.setattr(sandbox, "SNAP_LOCKS", tmp_path)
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


def test_run_job_hands_the_box_the_routing_config(tmp_path):
    _, wt = _repo_with_worktree(tmp_path)
    cfg = b'{"lanes": {}, "kinds": {}, "repos": {"workspace": "/tmp", "public": [], "safe": [], "private": [], "shared_dirs": []}, "quota": {}, "schedule": {"total": 1}, "marker": "from-host"}'
    cmd = (f'PYTHONPATH={ROOT / "src"} python3 -c \'import os; from swarm.core.config import load; '
           'p=os.environ["SWARM_ROUTING"]; assert p.startswith("/tmp/rjc-") and p.endswith(".routing"); print(load()["marker"])\'')
    rc, log, _, _ = job.run_job("box", "rjc", str(wt), cmd, "", 60, backend=FakeBox(), routing_cfg=cfg)
    assert rc == 0 and "from-host" in log, (rc, log)
    assert not list(pathlib.Path("/tmp").glob("rjc-*.routing"))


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


def test_own_worth_and_adopt_own(tmp_path):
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
    assert job.own_worth(str(wt), got) is True
    assert job.adopt_own(str(wt), "bj", got) is True and _git(wt, "rev-parse", "HEAD") == tip


def test_sandbox_once_forwards_branches(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["agent37"], "run_timeout_s": 60})
    import run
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
        seen["run_job"], seen["routing_cfg"] = list(branches), kw.get("routing_cfg")
        return 0, "", "", b""

    monkeypatch.setattr(offload.job, "prepare", fake_prepare)
    monkeypatch.setattr(offload.job, "run_job", fake_run_job)
    want = ["main", "lane/target-swarm"]
    state, _, _ = offload.sandbox_once(
        "plain", {"id": "rv-fwd", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true"}},
        (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "fwd.log", False,
        timeout=60, only=["agent37"], branches=want,
    )
    assert state == "ok" and seen == {"prepare": want, "run_job": want, "routing_cfg": st.routing.read_bytes()}


def _own_commit_box(swarm_stack, tmp_path, monkeypatch, cmd):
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
    monkeypatch.setattr(agent37, "get", b.get)
    monkeypatch.setattr(agent37, "drs", b.drs)
    monkeypatch.setattr(agent37, "MAX_IN", None, raising=False)
    monkeypatch.setattr(agent37, "opencode_cmd", lambda *a, **k: cmd)
    monkeypatch.setattr(agent37, "manifest_boot", lambda w: "true")
    monkeypatch.setattr(agent37, "kinds", lambda c: [])
    monkeypatch.setattr(agent37, "BOOTS", {})
    monkeypatch.setattr(r.sandbox_a37, "watch", lambda *a, **k: None)
    monkeypatch.setattr(r, "api_key", lambda *a, **k: "testkey")
    monkeypatch.setattr(r, "paused", {})
    monkeypatch.setattr(r, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r, "host_file_brief", lambda *a, **k: False)
    r.BOX_FAILS.clear()
    base = _git(wt, "rev-parse", "HEAD")
    task = {"id": "fx-job", "cwd": str(wt), "brief": "Fix a.txt and commit.\n", "opts": {"run": cmd}, "start": base}
    out = r.offload("plain", task, (str(repo), str(wt), "lane/job-swarm", base), task["brief"], 60)
    return out, wt, (pathlib.Path(r.OUT) / "fx-job.plain.log").read_text()


def test_offload_keeps_a_commit_made_on_the_jobs_own_branch(swarm_stack, tmp_path, monkeypatch):
    out, wt, log = _own_commit_box(swarm_stack, tmp_path, monkeypatch, "git checkout -qb own-work && echo two >> a.txt && git add a.txt && git commit -qm own-work && git rev-parse HEAD")
    sha = next(l.strip() for l in log.splitlines() if len(l.strip()) == 40 and all(c in "0123456789abcdef" for c in l.strip()))
    assert out[0] == "ok" and "commits=1" in out[1], out
    assert (wt / "a.txt").read_text() == "base\ntwo\n" and _git(wt, "rev-parse", "HEAD") == sha


def test_offload_keeps_a_detached_commit(swarm_stack, tmp_path, monkeypatch):
    out, wt, log = _own_commit_box(swarm_stack, tmp_path, monkeypatch, "git checkout -q --detach && echo two >> a.txt && git add a.txt && git commit -qm det-work && git rev-parse HEAD")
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
