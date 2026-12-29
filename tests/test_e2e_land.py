"""End-to-end landing path of the swarm, run against today's code, before it is rewritten.

Hermetic: temp dirs, a fixed routing.json and fake executables only. No network, no live state, no
real crss/bus/systemctl/notify call. Entry points driven: run.take/run.run (a fake lane command),
run.note, run.queue_tested_reviews, ops_loop.land, merge_train.run_tick, land_ready and the swarm CLI.

Order matters: the swarm_stack factory points SWARM_ROOT/SWARM_ROUTING at the temp dir, so it is
called before the project modules are imported (a module reads ROOT/routing once, at import).
"""
import argparse
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

from conftest import git, lane, mkrepo, point_root
from fixtures_land import (FAKE_LANE, LANE, add_worktree, land_cfg, make_branch, put_brief, ready,
                           res_briefs, row_for, rv_briefs, train_state)

LANE_DEF = lane(tool="opencode", model="test/plain", gateway="test", cap=1, privacy="any")


def _stack(swarm_stack, **kw):
    return swarm_stack({"plain": LANE_DEF}, **kw)


def _load_swarm():
    """The `swarm` CLI script as a module, with ROOT/SWARM_ROOT already pointed at the temp dir."""
    here = pathlib.Path(__file__).resolve().parent.parent
    loader = importlib.machinery.SourceFileLoader("swarm_cli_land", str(here / "src/swarm/cli.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_cli_land", loader))
    loader.exec_module(mod)
    return mod


def test_brief_lane_train_review_land_end_to_end(swarm_stack, tmp_path, fake_bin, monkeypatch):
    """One brief: the fake lane commits, STATUS is ok, the train rebases+tests, one review is queued beside it, a
    land verdict merges --no-ff, landed proof holds, and the brief/STATUS shapes readers expect survive."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.app import runner
    run = runner()
    from swarm.core.landing import train as merge_train
    from swarm.core.landing import proof as lp
    point_root(root, run, merge_train)
    fake_bin.add_runner_fakes(FAKE_LANE)
    repo = mkrepo(tmp_path / "repo")

    put_brief(root / "queue", "work", repo, "Add feat.py and commit it.")
    task = run.take(LANE)
    assert task and task["id"] == "work", task
    state, got, log = run.run(LANE, task)
    run.note(LANE, task["id"], state, got, log)
    assert state == "ok" and "commits=1" in got, (state, got)

    assert rv_briefs(root) == ["rv-work.md"], "the review is queued as the build ends"
    cfg = {**land_cfg(repo), "trailer": "Landed-By: robot"}
    out1 = merge_train.run_tick(root=root, cfg=cfg, now=time.time())
    assert "tested" in out1, out1
    assert run.queue_tested_reviews() == 0, "one review per change"
    rvtext = (root / "queue" / "rv-work.md").read_text()
    assert rvtext.startswith("cwd: ") and "\nlane: any\n" in rvtext
    assert "repo: " in rvtext and "commit: " in rvtext, rvtext

    ready(root, "work", "land")
    out2 = merge_train.run_tick(root=root, cfg=cfg, now=time.time() + 1)
    assert ": merged " in out2, out2
    assert (repo / "feat.py").read_text() == "feature\n", "main checkout holds the merged file"

    branch = "lane/work-swarm"
    assert branch in (root / "landed.txt").read_text().split(), "landed.txt must record the branch"
    ok, how = lp.landed_proof(str(repo), branch, "main", status_file=root / "STATUS.tsv")
    assert ok, how
    body = merge_train.git(str(repo), "log", "-1", "--format=%B")
    assert body.startswith("Merge lane/work-swarm") and body.endswith("Landed-By: robot"), body

    brief = (root / "taken" / "work.md").read_text()
    assert brief.startswith(f"cwd: {repo}\nlane: any\n"), brief
    row = row_for(root, "work")
    assert row[1] == LANE and row[2] == "work" and row[3] == "ok" and "commits=1" in row[4], row


def test_merge_message_names_the_tests_the_landing_deletes(swarm_stack, tmp_path):
    """A landing that removes a test names it in the merge message, before the trailer (CODE_QUALITY_1224, ASKS 829)."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_old.py").write_text("def test_gone():\n    assert True\n\ndef test_kept():\n    assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base test")
    make_branch(repo, "dt", [("tests/test_old.py", "def test_kept():\n    assert True\n")])
    add_worktree(root, repo, "dt")
    ready(root, "dt", "land")

    out = merge_train.run_tick(root=root, cfg={**land_cfg(repo), "trailer": "Landed-By: robot"}, now=time.time())
    assert ": merged " in out, out
    body = merge_train.git(str(repo), "log", "-1", "--format=%B")
    assert "Deleted tests: test_gone" in body, body
    assert "test_kept" not in body.split("Deleted tests:", 1)[1], body
    assert body.rstrip().endswith("Landed-By: robot"), body


def test_failing_landing_test_blocks_merge_and_leaves_main(swarm_stack, tmp_path):
    """A red landing test blocks the merge: state test-failed, main untouched, LANDING.md names it."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "cc", [("e.txt", "x\n")])
    add_worktree(root, repo, "cc")
    ready(root, "cc", "land")
    before = merge_train.git(str(repo), "rev-parse", "main")

    merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="test -f nope.txt"), now=time.time())

    stt = train_state(root, "lane/cc-swarm")
    assert stt.get("state") == "test-failed" and "test -f nope.txt" in stt.get("note", ""), stt
    assert merge_train.git(str(repo), "rev-parse", "main") == before, "main must not move on a red test"
    landing = (root / "LANDING.md").read_text()
    assert "blocked test" in landing and "test -f nope.txt" in landing, landing


def test_conflict_queues_one_resolver_not_two(swarm_stack, tmp_path):
    _check_conflict_queue(swarm_stack, tmp_path, overlap=True)


def test_disjoint_conflicts_queue_two_resolvers(swarm_stack, tmp_path):
    _check_conflict_queue(swarm_stack, tmp_path, overlap=False)


def _check_conflict_queue(swarm_stack, tmp_path, overlap):
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    C = "".join(f"l{i}\n" for i in range(20))
    D = "".join(f"m{i}\n" for i in range(20))
    (repo / "c.txt").write_text(C)
    (repo / "d.txt").write_text(D)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    make_branch(repo, "bb", [("c.txt", "theirs\n" + C[4:])])
    second = ("c.txt", "theirsC\n" + C[4:]) if overlap else ("d.txt", "theirsD\n" + D[4:])
    make_branch(repo, "bc", [second])
    (repo / "c.txt").write_text("mine\n" + C[4:])
    (repo / "d.txt").write_text("mineD\n" + D[4:])
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "main moves")
    for tid in ("bb", "bc"):
        add_worktree(root, repo, tid)
        ready(root, tid, "land")
    cfg = land_cfg(repo)

    for i in range(3):
        merge_train.run_tick(root=root, cfg=cfg, now=time.time() + i)
    expected = {"res-bb.md"} if overlap else {"res-bb.md", "res-bc.md"}
    assert set(res_briefs(root)) == expected
    first = {name: (root / "queue" / name).read_text() for name in expected}
    states = [train_state(root, f"lane/{t}-swarm").get("state") for t in ("bb", "bc")]
    assert states == ["resolving", "waiting-resolver" if overlap else "resolving"]
    for i in range(3, 6):
        merge_train.run_tick(root=root, cfg=cfg, now=time.time() + i)
    assert {name: (root / "queue" / name).read_text() for name in res_briefs(root)} == first
    assert not merge_train.git(str(repo), "show", "main:c.txt").startswith("theirs")
    assert not merge_train.git(str(repo), "show", "main:d.txt").startswith("theirsD")



def test_tick_train_land_nudge_concurrently_one_merge_one_review(swarm_stack, tmp_path, fake_bin,
                                                                 monkeypatch):
    """tick (the review gate), train, land (swarm CLI + ops_loop.land) and nudge run at once on one root:
    one READY branch merges once, the tested branch gets exactly one review, neither merges twice."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.app import runner
    run = runner()
    from swarm import ops_loop
    from swarm.core.landing import train as merge_train
    sw = _load_swarm()
    nudge = sw.nudge
    point_root(root, run, ops_loop, merge_train, nudge, sw.recipient)

    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "ee", [("e.txt", "ready work\n")])
    add_worktree(root, repo, "ee")
    ready(root, "ee", "land")
    make_branch(repo, "ff", [("f.py", "reviewed later\n")])
    add_worktree(root, repo, "ff")
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write(f"{time.strftime('%H:%MZ', time.gmtime())}\t{LANE}\tff\tok\tcommits=1\n")
    (root / "train.json").write_text(json.dumps({"branches": {"lane/ff-swarm": {
        "state": "tested", "repo": str(repo), "tid": "ff",
        "src": merge_train.git(str(repo), "rev-parse", "lane/ff-swarm"),
        "main": merge_train.git(str(repo), "rev-parse", "main")}}}))
    (root / "LAND_READY.tsv").write_text("")
    fake_crss = fake_bin.add("crss", 'echo "[]"')
    monkeypatch.setattr(nudge, "CRSS", str(fake_crss))

    cfg = land_cfg(repo)
    t0 = time.time()
    barrier = threading.Barrier(4)
    errors = []

    def guard(fn):
        try:
            barrier.wait(timeout=30)
            fn()
        except Exception as e:  # a duty may legitimately lose the train lock; a crash is the failure
            errors.append(e)

    def land():
        sw.cmd_land(argparse.Namespace(id=None, dry=False))
        ops_loop.land()

    threads = [
        threading.Thread(target=guard, args=(lambda: merge_train.run_tick(root=root, cfg=cfg, now=t0),)),
        threading.Thread(target=guard, args=(land,)),
        threading.Thread(target=guard, args=(lambda: run.queue_tested_reviews(),)),
        threading.Thread(target=guard, args=(nudge.main,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)

    assert not errors, errors
    merges = [l for l in merge_train.git(str(repo), "log", "--oneline", "main").splitlines()
              if "Merge lane/ee-swarm" in l]
    assert len(merges) == 1, merges
    assert merge_train.git(str(repo), "show", "main:e.txt") == "ready work"
    assert "f.py" not in git(repo, "ls-tree", "--name-only", "main").split() and not (repo / "f.py").exists(), \
        "the tested-but-unreviewed branch must not merge"
    assert rv_briefs(root) == ["rv-ff.md"], rv_briefs(root)


def test_held_dropped_and_pr_only_branches_never_merge(swarm_stack, tmp_path):
    """A held repo, a dropped branch and a pr_only repo are all left unmerged after a train pass."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)

    dropped_repo = mkrepo(tmp_path / "dropped")
    make_branch(dropped_repo, "d1", [("d.txt", "drop me\n")])
    add_worktree(root, dropped_repo, "d1")
    ready(root, "d1", "land")
    (root / "dropped.tsv").write_text("lane/d1-swarm\tdropped by operator\n")

    pr_repo = mkrepo(tmp_path / "pronly")
    make_branch(pr_repo, "p1", [("p.txt", "owner PR\n")])
    add_worktree(root, pr_repo, "p1")
    ready(root, "p1", "land")

    held_repo = mkrepo(tmp_path / "held")
    make_branch(held_repo, "h1", [("h.txt", "held\n")])
    add_worktree(root, held_repo, "h1")
    ready(root, "h1", "land")

    merge_train.run_tick(root=root, cfg={"auto": [str(dropped_repo), str(held_repo)],
                                         "pr_only": [str(pr_repo)], "hold": [str(held_repo)],
                                         "tests": {}}, now=time.time())

    for repo, br in ((dropped_repo, "d1"), (pr_repo, "p1"), (held_repo, "h1")):
        assert merge_train.git(str(repo), "rev-list", "--count", f"main..lane/{br}-swarm") != "0"
        assert not (repo / f"{br[0]}.txt").exists(), f"{br} must not be merged"
    assert "ready for owner PR" in (root / "LANDING.md").read_text()
    assert merge_train.git(str(pr_repo), "rev-parse", "-q", "--verify", "lane/p1-train") != ""


def test_second_train_pass_with_main_unchanged_does_no_rebase_or_test(swarm_stack, tmp_path):
    """An already-tested branch on an unchanged main is not rebased or tested again on the next pass."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "gg", [("g.py", "work\n")])
    add_worktree(root, repo, "gg")
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write(f"{time.strftime('%H:%MZ', time.gmtime())}\t{LANE}\tgg\tok\tcommits=1\n")
    counter = tmp_path / "test-runs"
    cfg = land_cfg(repo, tests=f"sh -c 'echo run >> {counter}; true'")
    before = merge_train.git(str(repo), "rev-parse", "main")

    merge_train.run_tick(root=root, cfg=cfg, now=time.time())
    assert counter.read_text().count("run") == 1, "the first pass tests once"
    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time() + 1)
    assert counter.read_text().count("run") == 1, "the second pass must not re-run the test"
    assert "tested on the same main and branch" in out, out
    assert merge_train.git(str(repo), "rev-parse", "main") == before
    assert train_state(root, "lane/gg-swarm").get("state") == "tested"



@pytest.mark.parametrize("change", ["dependency", "rename", "unrelated", "same-file"])
def test_owner_pr_retests_on_changed_main(swarm_stack, tmp_path, change):
    root = _stack(swarm_stack).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    lines = "# base\n" * 20
    (repo / "use.py").write_text(lines)
    (repo / "lib.py").write_text("f = 1\n")
    git(repo, "add", "use.py", "lib.py")
    git(repo, "commit", "-qm", "base")
    branch = make_branch(repo, "gg", [("use.py", "from lib import f\n" + lines)])
    add_worktree(root, repo, "gg")
    ready(root, "gg", "land")
    counter = tmp_path / "test-runs"
    cfg = {"pr_only": [str(repo)], "tests": {repo.name: f"sh -c 'echo run >> {counter}; python3 -B use.py'"}}
    assert "ready for owner PR" in merge_train.run_tick(root=root, cfg=cfg, now=time.time())
    assert counter.read_text().count("run") == 1
    if change == "rename":
        git(repo, "mv", "use.py", "moved.py")
    elif change == "same-file":
        (repo / "use.py").write_text(lines + "# end\n")
    else:
        (repo / ("lib.py" if change == "dependency" else "other.txt")).write_text("g = 2\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "main moves")
    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time() + 1)
    assert counter.read_text().count("run") == 2, out
    passed = change in ("unrelated", "same-file")
    assert ("ready for owner PR" in out) == passed
    assert train_state(root, branch)["state"] == ("tested" if passed else "test-failed")


def test_swarm_run_takes_a_brief_stops_on_sigterm_and_a_restart_keeps_the_job(swarm_stack, tmp_path, fake_bin):
    """`swarm run` started as swarm.service starts it: it takes a brief, stops on SIGTERM with the job back in queue/, and the
    next start finishes it (ok row with its commit) and stops cleanly. The lane's first call hangs, so the stop lands mid-job."""
    st = _stack(swarm_stack); (tmp_path / "home").mkdir(); started = tmp_path / "started"
    fake_bin.add_runner_fakes(f"if [ ! -e {started} ]; then touch {started}; sleep 60; fi\n" + FAKE_LANE)
    repo = mkrepo(tmp_path / "repo"); put_brief(st.root / "queue", "work", repo, "Add feat.py and commit it.")
    env = {**os.environ, "HOME": str(tmp_path / "home"), "SWARM_COPY_ACTS": "1", "SWARM_UV_RUN": "1", "PYTHONFAULTHANDLER": "1"}
    status = lambda: (st.root / "STATUS.tsv").read_text()

    def serve_until(done):
        p = subprocess.Popen([sys.executable, str(pathlib.Path(__file__).resolve().parent.parent / "swarm"), "run"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            end = time.time() + 60
            while time.time() < end and p.poll() is None and not done(): time.sleep(0.5)
            reached = done() and p.poll() is None
        finally:
            p.terminate()
            try: out = p.communicate(timeout=30)[0]
            except subprocess.TimeoutExpired: p.kill(); out = p.communicate()[0] + "\nno clean stop"
        assert reached and "Traceback" not in out and "no clean stop" not in out, status() + out[-2000:]

    serve_until(started.exists)
    assert (st.root / "queue" / "work.md").exists() and not list((st.root / "taken").glob("*.md")), status()
    serve_until(lambda: "\twork\tok\tcommits=1" in status())
    assert "worker died" not in status() and "\tfail" not in status(), status()   # a stop and its worker may both try to move the brief; the loser only notes it
    assert (st.root / "done" / "work.md").exists()


def test_a_second_runner_is_refused_and_jobs_never_hold_the_runner_lock(swarm_stack, tmp_path):
    """One queue, one runner; a job outlives the runner, so it must not inherit the lock and keep the next start out."""
    st = _stack(swarm_stack)
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    lock = run._take_runner_lock()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], close_fds=True)
    try:
        assert not os.get_inheritable(lock.fileno())
        env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_UV_RUN": "1"}
        r = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve().parent.parent / "swarm"), "run"], env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode != 0 and "a runner is already active" in r.stderr, r.stdout + r.stderr
        lock.close()
        run._take_runner_lock().close()   # free at once, though the child is still running
    finally:
        child.kill(); child.wait()


def test_the_first_start_makes_the_state_folder(tmp_path):
    """The lock comes before everything else a start does, so it also has to make a folder that is not there yet."""
    new = tmp_path / "deep" / "state"
    env = {**os.environ, "SWARM_ROOT": str(new), "PYTHONPATH": str(pathlib.Path(__file__).resolve().parent.parent / "src")}
    r = subprocess.run([sys.executable, "-c", "import swarm.cli, swarm.app; swarm.app.runner()._take_runner_lock().close()"], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and (new / "runner.lock").exists(), r.stderr


def test_worktree_reuses_existing_linked_worktree(swarm_stack, tmp_path):
    """A branch already checked out in a linked worktree is reused by worktree(), never a second add."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.app import runner
    run = runner()
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")

    ext1 = tmp_path / "precreated"
    git(repo, "worktree", "add", "-q", "-b", "lane/t1-swarm", str(ext1), "main")
    task = {"id": "t1", "cwd": str(ext1), "brief": "b", "opts": {}}
    cwd, tree = run.worktree(task)
    assert tree[1] == ext1 and pathlib.Path(cwd) == ext1 and tree[2] == "lane/t1-swarm", (cwd, tree)
    assert not (root / "work" / "t1").exists()
    assert run.receipt(task, tree, None).startswith("no-change") and ext1.is_dir(), "external reused worktree must not be removed"
    (ext1 / "new.txt").write_text("x\n")
    git(ext1, "add", "new.txt")
    git(ext1, "commit", "-qm", "work")
    assert "commits=1 " in run.receipt(task, tree, None), run.receipt(task, tree, None)

    ext2 = tmp_path / "reviewed"
    git(repo, "worktree", "add", "-q", "-b", "lane/target-swarm", str(ext2), "main")
    task2 = {"id": "pp-target", "cwd": str(repo), "brief": "b", "opts": {"branch": "lane/target-swarm"}}
    cwd2, tree2 = run.worktree(task2)
    assert tree2[1] == ext2 and pathlib.Path(cwd2) == ext2 and tree2[2] == "lane/target-swarm", (cwd2, tree2)
    assert run.receipt(task2, tree2, None).startswith("no-change") and ext2.is_dir()
    assert git(repo, "branch", "--list", "lane/target-swarm").strip(), "reused branch must stay"
