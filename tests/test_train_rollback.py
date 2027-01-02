"""The merge train never puts main back to an older state (a rewritten branch did, 12-23: 104 files)."""
import pathlib, subprocess, sys, time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from swarm.core.landing import testrun, train as M
from swarm.core import execute
from swarm.core.landing import restack as rebase

LANES = {"l": {"trailer": "T <t@t>"}}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for k, v in dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t").items(): monkeypatch.setenv(k, v)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: False)
    for d in ("work", "out", "queue", "done"): (tmp_path / d).mkdir()
    r = tmp_path / "repo"; r.mkdir()
    git(r, "init", "-q", "-b", "main")
    commit(r, "base", a="a", x="x", **{f"n{i}": "old" for i in range(4)})
    return r


def git(r, *a, ok=True):
    p = subprocess.run(["git", "-C", str(r), *a], capture_output=True, text=True)
    assert not ok or p.returncode == 0, p.stderr
    return p.stdout.strip()


def commit(r, msg, **files):
    for f, text in files.items(): (r / f).write_text(text + "\n")
    git(r, "add", "-A"); git(r, "commit", "-qm", msg)


def side_merged(r, name):
    """A lane branch that merged another branch and resolved a conflict in it; main has moved in between."""
    git(r, "checkout", "-qb", "side"); commit(r, "side", x="side")
    git(r, "checkout", "-q", "main"); commit(r, "landed work", x="mainx", **{f"n{i}": "new" for i in range(4)})
    git(r, "checkout", "-qb", f"lane/{name}-swarm"); git(r, "merge", "-q", "side", ok=False); commit(r, "merge side, resolved", x="both")


def train(tmp_path, repo, name):
    git(repo, "checkout", "-q", "main")
    (tmp_path / "out" / f"rv-{name}.ok.log").write_text("VERDICT: land\n")
    git(repo, "worktree", "add", "-q", str(tmp_path / "work" / name), f"lane/{name}-swarm")
    return M.run_tick(root=tmp_path, cfg={"auto": [str(repo)], "tests": {"repo": "true"}})


def test_trailer_rewrite_changes_no_file(repo):
    side_merged(repo, "job")
    before = git(repo, "diff", "--name-only", "main", "HEAD")
    assert execute.rewrite_trailers(str(repo), "main", "T <t@t>", LANES)
    assert git(repo, "diff", "--name-only", "main", "HEAD") == before == "x"
    old_parents = [p for c in git(repo, "rev-list", "--parents", "main..HEAD").splitlines() for p in c.split()[1:]]
    assert git(repo, "merge-base", "main", "side") in old_parents, "the side commit keeps its own old parent"


@pytest.mark.parametrize("main_moves", [False, True])
def test_a_branch_with_merges_lands_with_its_resolution(tmp_path, repo, main_moves):
    side_merged(repo, "job")
    if main_moves: git(repo, "checkout", "-q", "main"); commit(repo, "more", m="m")
    out = train(tmp_path, repo, "job")
    assert "merged" in out, out
    show = lambda f: git(repo, "show", f"main:{f}")
    assert show("x") == "both" and show("n1") == "new" and (not main_moves or show("m") == "m")


def test_restack_leaves_a_branch_with_merges_alone(repo):
    side_merged(repo, "job"); tip = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main"); commit(repo, "more", m="m")
    assert rebase.rebase_branch(str(repo), "lane/job-swarm", "main") == ("skip", tip)


def test_a_branch_that_undoes_main_is_refused_with_its_files(tmp_path, repo):
    old = git(repo, "rev-parse", "HEAD^{tree}")
    commit(repo, "landed work", **{f"n{i}": "new" for i in range(4)})
    bad = git(repo, "commit-tree", old, "-p", "main", "-m", "job on the wrong parent")
    git(repo, "branch", "lane/bad-swarm", bad)
    out = train(tmp_path, repo, "bad")
    assert "refused undoes landed work on main in 4 files: n0, n1, n2, n3" in out, out
    assert git(repo, "show", "main:n1") == "new"
    assert "parked" in M.run_tick(root=tmp_path, cfg={"auto": [str(repo)], "tests": {"repo": "true"}})


def test_a_git_revert_is_no_roll_back(repo):
    commit(repo, "landed work", **{f"n{i}": "new" for i in range(4)})
    git(repo, "checkout", "-qb", "lane/undo-swarm"); git(repo, "revert", "--no-edit", "HEAD")
    assert M._tree_gate(str(repo), "main", "lane/undo-swarm", "lane/undo-swarm") == ""
    git(repo, "commit", "-q", "--amend", "--allow-empty", "-m", "undo"); git(repo, "commit", "-q", "--allow-empty", "-m", "This reverts commit abc")
    assert "undoes landed work" in M._tree_gate(str(repo), "main", "lane/undo-swarm", "lane/undo-swarm"), "the words alone excuse no file"


def test_a_refused_resolver_output_is_not_bought_again(tmp_path, repo):
    old = git(repo, "rev-parse", "HEAD^{tree}")
    git(repo, "checkout", "-qb", "lane/k-swarm"); commit(repo, "job", x="job")
    git(repo, "checkout", "-q", "main"); commit(repo, "landed work", x="mainx", **{f"n{i}": "new" for i in range(4)})
    assert "resolving res-k" in train(tmp_path, repo, "k")
    git(repo, "branch", "lane/res-k-swarm", git(repo, "commit-tree", old, "-p", "main", "-m", "resolved on an old tree"))
    (tmp_path / "queue" / "res-k.md").rename(tmp_path / "done" / "res-k.md"); (tmp_path / "out" / "res-k.ok.log").write_text("ok\n")
    again = lambda: M.run_tick(root=tmp_path, cfg={"auto": [str(repo)], "tests": {"repo": "true"}})
    assert "refused undoes landed work on main" in again()
    for _ in range(2): assert "parked on the same" in again()
    assert not list((tmp_path / "queue").glob("*.md")) and git(repo, "show", "main:n1") == "new"


def test_a_train_tree_that_is_not_the_plain_merge_is_refused(repo):
    git(repo, "checkout", "-qb", "lane/w-swarm"); commit(repo, "work", w="w")
    git(repo, "checkout", "-q", "main"); commit(repo, "more", m="m")
    git(repo, "checkout", "-qb", "good", "lane/w-swarm"); git(repo, "rebase", "-q", "main")
    assert M._tree_gate(str(repo), "main", "lane/w-swarm", "good") == ""
    commit(repo, "lost", m="gone")
    assert M._tree_gate(str(repo), "main", "lane/w-swarm", "good") == "train tree differs from a plain merge in: m"


def test_trailer_rewrite_keeps_fork_point_when_main_moves(repo):
    fork = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "job")
    commit(repo, "work", work="work")
    git(repo, "checkout", "-q", "main")
    commit(repo, "landed_later", landed_later="landed_later")
    moved = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "job")
    assert execute.rewrite_trailers(str(repo), moved, "M <m@x>", {})
    assert git(repo, "rev-parse", "HEAD^") == fork
    assert git(repo, "diff", "--name-only", "HEAD^", "HEAD") == "work"


def test_box_gap_then_host_timeout_is_timeout_not_red_stack(tmp_path, repo, monkeypatch):
    """A host timeout after a box environment gap still reports a timeout so _batch_green stops instead of bisecting."""
    import time
    from swarm.core.landing import testrun

    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: True)
    monkeypatch.setattr(testrun, "_run_tests_sandbox", lambda cmd, wt, cap=None: (False, "No module named boxdep"))
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (False, "timeout 900 s"))
    ok, tail = testrun._run_tests("pytest", repo)
    assert ok is False
    assert tail.startswith("timeout 900 s (host)")
    with monkeypatch.context() as m:   # without boxrun the swarm's own suite goes straight to the host
        m.setattr(testrun, "ROOT", repo)
        m.setattr(testrun.shutil, "which", lambda n: None)
        git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "train-wt"))
        assert "box" not in testrun._run_tests("pytest", tmp_path / "train-wt")[1]

    ready = []
    for name in ("b1", "b2"):
        git(repo, "checkout", "-qb", f"lane/{name}-swarm", "main")
        commit(repo, name, **{f"{name}.txt": name})
        ready.append((f"lane/{name}-swarm", name, "", ""))
    git(repo, "checkout", "-q", "main")
    wt = tmp_path / "batch-wt"
    calls = []

    def fake_run_tests(cmd, worktree, cap=None):
        calls.append(cmd)
        return ok, tail

    monkeypatch.setattr(testrun, "_run_tests", fake_run_tests)
    st = {"branches": {}, "stack_max": {"repo": 4}}
    branches, trees = testrun._batch_green(
        tmp_path, str(repo), wt, "main", st, ready, 4, {"repo": "true"}, "repo", time.monotonic() + 60,
    )
    assert branches == []
    assert not trees
    assert len(calls) == 1
    assert st["stack_max"]["repo"] == 2


def test_red_member_of_a_stack_costs_one_full_run_per_probe_not_per_file(tmp_path, repo, monkeypatch):
    """A stack of 4 with one red member (b3, bad.txt) and a suite that names its failing file. Before: the stack and each bisect probe
    ran the full suite (3 full runs). After: a probe first reruns only the named file, so a red probe costs no full run
    (2 full runs, 2 narrow). The green prefix (b1, b2) still gets its full run; b3 is refused."""
    import time
    from swarm.core.landing import testrun

    ready_items = []
    for name in ("b1", "b2", "b3", "b4"):
        git(repo, "checkout", "-qb", f"lane/{name}-swarm", "main")
        commit(repo, name, **({"bad.txt": "x"} if name == "b3" else {f"{name}.txt": name}))
        ready_items.append((f"lane/{name}-swarm", name, "", ""))
        git(repo, "checkout", "-q", "main")
    calls = []

    def fake_run_tests(cmd, worktree, cap=None):
        calls.append("full" if "tests -q" in cmd else "narrow")
        if (pathlib.Path(worktree) / "bad.txt").exists():
            return False, "1 failed, 3 passed (host); FAILED tests/test_bad.py::test_bad"
        return True, ""

    monkeypatch.setattr(testrun, "_run_tests", fake_run_tests)
    st = {"branches": {}, "stack_max": {}}
    branches, trees = testrun._batch_green(tmp_path, str(repo), tmp_path / "batch-wt", "main", st, ready_items, 4,
                                           {"repo": "python -m pytest tests -q"}, "repo", time.monotonic() + 60)
    assert branches == ["lane/b1-swarm", "lane/b2-swarm"]
    assert calls.count("full") == 2 and calls.count("narrow") == 2, calls


def test_one_green_member_of_a_red_stack_is_not_tested_twice(tmp_path, repo):
    """The red-stack scan already ran the only green member's own tree: the one-member combined stack uses that verdict."""
    import time

    ready_items = []
    for name in ("good", "bad"):
        git(repo, "checkout", "-qb", f"lane/{name}-swarm", "main")
        commit(repo, name, **({"bad.txt": "x"} if name == "bad" else {"good.txt": name}))
        ready_items.append((f"lane/{name}-swarm", name, "", ""))
    git(repo, "checkout", "-q", "main")
    calls = []

    def fake_run_tests(cmd, worktree, cap=None):
        calls.append(cmd)
        return (not (pathlib.Path(worktree) / "bad.txt").exists()), ""

    st = {"branches": {}, "stack_max": {}}
    branches, trees = testrun._batch_green(tmp_path, str(repo), tmp_path / "batch-wt", "main", st, ready_items, 4,
                                           {"repo": "python -m pytest tests -q"}, "repo", time.monotonic() + 60,
                                           run_tests=fake_run_tests, workers=2)
    assert branches == ["lane/good-swarm"]
    assert list(trees.values()) == [True]
    assert len(calls) == 3, calls


def test_a_red_interaction_bisect_starts_from_the_solo_green_prefix(tmp_path, repo):
    import time

    ready_items = []
    for name in ("one", "two", "three"):
        git(repo, "checkout", "-qb", f"lane/{name}-swarm", "main")
        commit(repo, name, **{f"{name}.txt": name})
        ready_items.append((f"lane/{name}-swarm", name, "", ""))
    git(repo, "checkout", "-q", "main")
    calls = []

    def fake_run_tests(cmd, worktree, cap=None):
        calls.append(cmd)
        files = {p.name for p in pathlib.Path(worktree).glob("*.txt")}
        return (not {"two.txt", "three.txt"} <= files), ""

    st = {"branches": {}, "stack_max": {}}
    branches, trees = testrun._batch_green(tmp_path, str(repo), tmp_path / "batch-wt", "main", st, ready_items, 4,
                                           {"repo": "python -m pytest tests -q"}, "repo", time.monotonic() + 60,
                                           run_tests=fake_run_tests, workers=2)
    assert branches == ["lane/one-swarm", "lane/two-swarm"]
    assert len(calls) == 6, calls


def test_trailer_rewrite_keeps_both_parents_of_a_merge(repo):
    git(repo, "checkout", "-qb", "side")
    commit(repo, "side", side="side")
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-qb", "job")
    commit(repo, "work", work="work")
    base = git(repo, "rev-parse", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "join", "side")
    assert execute.rewrite_trailers(str(repo), base, "M <m@x>", {})
    assert len(git(repo, "rev-list", "--parents", "-1", "HEAD").split()) == 3


def test_box_test_failure_confirms_only_failed_files_on_host(tmp_path, repo, monkeypatch):
    """A real box failure is confirmed with the named failing files, not another full suite on the host; a box gap still uses the host."""
    from swarm.core.landing import testrun

    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: True)
    cmd = "python3 -m pytest tests -q"
    narrow = "python3 -m pytest tests/test_bad.py -q"
    box_fail = "1 failed in box; FAILED tests/test_bad.py::test_bad"
    host = []
    monkeypatch.setattr(testrun, "_run_tests_sandbox", lambda cmd_, wt, cap=None: (False, box_fail))
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd_, wt, cap=None: (host.append(cmd_), (True, "host pass"))[1])
    ok, tail = testrun._run_tests(cmd, repo)
    assert ok is True and "host pass (host files)" in tail and "box: " + box_fail in tail and host == [narrow]

    host.clear()
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd_, wt, cap=None: (host.append(cmd_), (False, "host fail"))[1])
    ok, tail = testrun._run_tests(cmd, repo)
    assert ok is False and "host fail (host)" in tail and "box: " + box_fail in tail and host == [narrow]

    host.clear()
    monkeypatch.setattr(testrun, "_run_tests_sandbox", lambda cmd_, wt, cap=None: (False, "1 failed in box"))
    ok, tail = testrun._run_tests(cmd, repo)
    assert ok is False and tail == "1 failed in box" and not host, "a box failure with no named file is not rechecked by a full host suite"

    monkeypatch.setattr(testrun, "_run_tests_sandbox", lambda cmd_, wt, cap=None: (False, "No module named x"))
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd_, wt, cap=None: (host.append(cmd_), (False, "host fail"))[1])
    ok, tail = testrun._run_tests(cmd, repo)
    assert ok is False and tail == "host fail (host)" and host == [cmd]

    host.clear()
    check = "python3 -m py_compile x.py && git diff --check main..HEAD"
    monkeypatch.setattr(testrun, "_run_tests_sandbox", lambda cmd_, wt, cap=None: (False, "compile failed in box"))
    ok, tail = testrun._run_tests(check, repo)
    assert ok is False and "host fail (host)" in tail and host == [check], "a non-test syntax check keeps the cheap host fallback"


def test_remote_swarm_suite_pass_fallback_and_confirm(tmp_path, repo, monkeypatch):
    from types import SimpleNamespace
    from swarm.core import settings
    from swarm.core.landing import testrun

    monkeypatch.setattr(testrun, "ROOT", repo)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: False)
    monkeypatch.setattr(testrun, "_SSH", None)
    monkeypatch.setitem(settings.SETTINGS, "landing.remote_tests_cmd", (["elsewhere", "--in", "{dir}", "{cmd}"], ""))
    monkeypatch.setitem(settings.SETTINGS, "landing.test_timeout_s", (70, ""))
    monkeypatch.setattr(testrun.shutil, "which", lambda name: "/usr/bin/elsewhere" if name == "elsewhere" else None)
    host, box = [], []
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (host.append(cmd), (True, "host pass"))[1])

    real_run = testrun.subprocess.run

    def fake_run(cmd, **kw):
        if cmd and cmd[0] == "elsewhere":
            box.append((cmd, kw))
            return fake_run.reply
        return real_run(cmd, **kw)

    monkeypatch.setattr(testrun.subprocess, "run", fake_run)
    cmd = "python3 -m pytest tests -q"
    boxcmd = testrun._box_cmd(cmd, repo)
    assert f"{testrun._uv_pytest(repo)} tests -q" in boxcmd
    fake_run.reply = SimpleNamespace(returncode=0, stdout="1 passed in 0.1s\n", stderr="")
    assert testrun._run_tests(cmd, repo) == (True, "1 passed in 0.1s")
    assert not host and box[0][0] == ["elsewhere", "--in", str(repo), boxcmd]
    assert box[0][1]["timeout"] > 70
    fake_run.reply = SimpleNamespace(returncode=124, stdout="", stderr="")
    assert testrun._run_tests(cmd, repo) == (None, "box test timeout 70 s")

    fake_run.reply = SimpleNamespace(returncode=75, stdout="", stderr="could not get a job user on the box (exit 255), run here or retry\n")
    assert testrun._run_tests(cmd, repo) == (True, "host pass") and host == [cmd]

    host.clear()
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (host.append(cmd), (False, "host fail"))[1])
    fake_run.reply = SimpleNamespace(returncode=1, stdout="FAILED tests/test_x.py::test_x\n1 failed in 0.2s\n", stderr="")
    ok, tail = testrun._run_tests(cmd, repo)
    assert ok is False and "host fail (host); box: 1 failed in 0.2s; FAILED tests/test_x.py::test_x" == tail
    assert host == ["python3 -m pytest tests/test_x.py -q"]


def test_a_busy_box_is_retried_once_before_the_host_fallback(tmp_path, repo, monkeypatch):
    """rc 75 (no job user / box unreachable) is transient: boxrun itself says run here or retry, so one retry
    may still take the test off the host before the serial host fallback burns the pass."""
    from types import SimpleNamespace
    from swarm.core import settings
    from swarm.core.landing import testrun

    monkeypatch.setattr(testrun, "ROOT", repo)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: False)
    monkeypatch.setattr(testrun, "_SSH", None)
    monkeypatch.setitem(settings.SETTINGS, "landing.remote_tests_cmd", (["elsewhere", "--in", "{dir}", "{cmd}"], ""))
    monkeypatch.setitem(settings.SETTINGS, "landing.test_timeout_s", (70, ""))
    monkeypatch.setattr(testrun.shutil, "which", lambda name: "/usr/bin/elsewhere" if name == "elsewhere" else None)
    host, box = [], []
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (host.append(cmd), (True, "host pass"))[1])
    replies = [SimpleNamespace(returncode=75, stdout="", stderr="could not get a job user on the box (exit 255), run here or retry\n"),
               SimpleNamespace(returncode=0, stdout="1 passed in 0.1s\n", stderr="")]

    real_run = testrun.subprocess.run

    def fake_run(cmd, **kw):
        if cmd and cmd[0] == "elsewhere":
            box.append(cmd)
            return replies.pop(0)
        return real_run(cmd, **kw)

    monkeypatch.setattr(testrun.subprocess, "run", fake_run)
    cmd = "python3 -m pytest tests -q"
    assert testrun._run_tests(cmd, repo) == (True, "1 passed in 0.1s")
    assert len(box) == 2 and not host, "the busy box was retried once and its pass was taken"

    replies.append(SimpleNamespace(returncode=75, stdout="", stderr="could not get a job user on the box (exit 255), run here or retry\n"))
    replies.append(SimpleNamespace(returncode=75, stdout="", stderr="ssh box acquire failed: pool empty\n"))
    box.clear()
    try:
        testrun._run_tests_remote(cmd, repo)
        raise AssertionError("still-unavailable box must raise")
    except RuntimeError as e:
        assert "rc 75" in str(e) and "pool empty" in str(e), str(e)
    assert len(box) == 2


def test_failed_test_names_are_kept_beside_the_count_line(tmp_path, repo, monkeypatch):
    """A red note names the failing tests (FAILED lines, capped) after the count line, so callers still read the count first."""
    from types import SimpleNamespace
    from swarm.core.landing import testrun

    out = "FAILED tests/test_a.py::test_x - AssertionError: nope\nFAILED tests/test_b.py::test_y\nERROR tests/test_c.py::test_z\n2 failed, 1300 passed in 5s\n"
    assert testrun._failed_lines(out) == "; FAILED tests/test_a.py::test_x tests/test_b.py::test_y tests/test_c.py::test_z"
    assert testrun._failed_lines(out, cap=2) == "; FAILED tests/test_a.py::test_x tests/test_b.py::test_y"
    assert testrun._failed_lines("1358 passed in 6s\n") == ""
    assert testrun._failed_lines("FAILED tests/test_a.py::test_x\nFAILED tests/test_a.py::test_x\n") == "; FAILED tests/test_a.py::test_x"

    fake = lambda reply: monkeypatch.setattr(testrun.subprocess, "run", lambda *a, **k: reply)
    fake(SimpleNamespace(returncode=1, stdout=out, stderr=""))
    ok, tail = testrun._run_tests_host("pytest", repo)
    assert ok is False and tail.startswith("2 failed, 1300 passed in 5s") and "FAILED tests/test_a.py::test_x" in tail
    fake(SimpleNamespace(returncode=0, stdout="1358 passed in 6s\n", stderr=""))
    assert testrun._run_tests_host("pytest", repo) == (True, "1358 passed in 6s")
    assert testrun._box_verdict(1, out) == (False, "2 failed, 1300 passed in 5s; FAILED tests/test_a.py::test_x tests/test_b.py::test_y tests/test_c.py::test_z")
    assert testrun._box_verdict(0, "1358 passed in 6s\n") == (True, "1358 passed in 6s")


def test_ssh_cleanup_failure_does_not_skip_snapshot_cleanup(tmp_path, repo, monkeypatch):
    from swarm.core.landing import testrun

    class Ssh:
        def take_slot(self): return True
        def create(self, *a, **k): return "job1.tok.merge-train"
        def cleanup(self, did): raise RuntimeError("box cleanup failed")
        def release_slot(self): self.released = True

    class Snap:
        cleaned = False
        def cleanup(self): self.cleaned = True

    ssh, snap = Ssh(), Snap()
    from swarm.boxes import job
    monkeypatch.setattr(testrun, "_JOB", job)
    monkeypatch.setattr(testrun, "_SSH", ssh)
    monkeypatch.setattr(testrun, "_ROUTING_LOAD", lambda: {"schedule": {}})
    monkeypatch.setattr(testrun._JOB, "prepare", lambda *a, **k: {"snap": snap})
    monkeypatch.setattr(testrun._JOB, "run_job", lambda *a, **k: (0, "1 passed\n", b"", b""))
    assert testrun._run_tests_ssh("true", repo) == (True, "1 passed")
    assert snap.cleaned and ssh.released


def test_ssh_test_box_used_only_for_allowed_repo(tmp_path, repo, monkeypatch):
    from swarm.core.landing import testrun

    class Ssh:
        def __init__(self, ok, slot=True): self.ok, self.slot, self.calls = ok, slot, []
        def available(self): return True
        def allowed(self, wt): self.calls.append(("allowed", str(wt))); return self.ok
        def take_slot(self): self.calls.append("take"); return self.slot
        def release_slot(self): self.calls.append("release")
        def create(self, *a, **k): self.calls.append(("create", k)); return "job1.tok.merge-train"
        def cleanup(self, did): self.calls.append(("cleanup", did))

    ssh, runs = Ssh(True), []
    from swarm.boxes import job
    monkeypatch.setattr(testrun, "_JOB", job)
    monkeypatch.setattr(testrun, "_SSH", ssh)
    monkeypatch.setattr(testrun, "_ROUTING_LOAD", lambda: {"schedule": {}, "sandbox": {"provider": ["agent37"]}})
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: False)
    monkeypatch.setattr(testrun, "ROOT", tmp_path / "root")
    monkeypatch.setattr(testrun._JOB, "prepare", lambda *a, **k: {"snap": type("S", (), {"cleanup": lambda self: None})()})
    monkeypatch.setattr(testrun._JOB, "run_job", lambda did, tid, wt, cmd, collect, timeout, **kw: (runs.append((kw["backend"] is ssh, kw)), (0, "1 passed in 0.1s\n", b"", b""))[1])
    monkeypatch.setattr(testrun, "_run_tests_host", lambda *a: pytest.fail("the host was used instead"))
    assert testrun._run_tests("pytest -q", repo) == (True, "1 passed in 0.1s")
    assert runs and runs[0][0] and "release" in ssh.calls and ("cleanup", "job1.tok.merge-train") in ssh.calls
    assert not any(c[0] == "create" and c[1].get("mirror") for c in ssh.calls), "no repo mirror grant for test runs"

    denied, host = Ssh(False), []
    monkeypatch.setattr(testrun, "_SSH", denied)
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (host.append(cmd), (True, "host pass"))[1])
    assert testrun._run_tests("pytest -q", repo) == (True, "host pass")
    assert denied.calls and all(c[0] == "allowed" for c in denied.calls) and host == ["pytest -q"]

    full, host = Ssh(True, slot=False), []
    monkeypatch.setattr(testrun, "_SSH", full)
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (host.append(cmd), (True, "host pass"))[1])
    assert testrun._run_tests("pytest -q", repo) == (True, "host pass")
    assert "take" in full.calls and not any(c[0] == "create" for c in full.calls if isinstance(c, tuple)) and host == ["pytest -q"]


def test_trailer_rewrite_carries_the_lane_and_model_trailer_onto_every_commit(repo, monkeypatch):
    git(repo, "checkout", "-qb", "job")
    commit(repo, "work", w="w")
    base = git(repo, "rev-parse", "main")
    assert execute.rewrite_trailers(str(repo), base, "T <t@t>", LANES)
    msgs = git(repo, "log", "--format=%B", f"{base}..HEAD")
    assert "Co-Authored-By: T <t@t>" in msgs, msgs
    from swarm.core import pools as _pools
    monkeypatch.setitem(_pools.R, "lanes", {"devin": {"tool": "devin", "model": "swe-2-1",
                                                    "trailer_by_model": {"swe-2-1": "Devin", "swe-2-1-max": "Devin Max"}}})
    assert execute.used_model("devin", {"opts": {"model": "swe-2-1-max"}}) == ("swe-2-1-max", "Devin Max")
    assert execute.used_model("devin", {"opts": {}})[1] == "Devin"


def test_a_test_run_on_a_box_never_takes_the_config_along(tmp_path):
    """It names servers, keys and private repos, and the suite makes its own from the example."""
    assert testrun._box_cmd("python3 -m pytest -q", tmp_path) == f"{testrun._uv_pytest(tmp_path)} -q"


def test_settle_skips_the_full_run_when_the_prefix_trees_are_already_green(tmp_path, repo, monkeypatch):
    import types as _types
    git(repo, "checkout", "-qb", "lane/x-swarm")
    commit(repo, "x", xx="x")
    git(repo, "checkout", "-q", "main")
    tree = git(repo, "rev-parse", "lane/x-swarm^{tree}")
    main_sha = git(repo, "rev-parse", "main")
    merged = git(repo, "rev-parse", "lane/x-swarm")
    wt = tmp_path / "work" / "train-repo"
    git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
    p = M.Pass(tmp_path, {"auto": [str(repo)], "tests": {"repo": "true"}}, time.time())
    p.st["branches"] = {}
    calls = []
    p._test = lambda cmd, w, cap=None: (calls.append(cmd), (True, ""))[1]
    p._move_main = lambda run, new: "no"
    pend = _types.SimpleNamespace(branch="lane/x-swarm", candidate="lane/x-swarm", source="lane/x-swarm", tid="x",
                                  merged=merged, sha_main=main_sha, tcmd="true", item=None, repo=str(repo), main="main", train=merged)
    run = _types.SimpleNamespace(repo=str(repo), wt=wt, base_ref="main", main="main", green={tree: True},
                                pending=[pend], approved=[pend.item], count=1, passed=[], conflicts=set())
    p.settle(run)
    assert not calls, calls
    run2 = _types.SimpleNamespace(repo=str(repo), wt=wt, base_ref="main", main="main", green={},
                                  pending=[pend], approved=[pend.item], count=1, passed=[], conflicts=set())
    p.settle(run2)
    assert calls == ["true"], calls


def test_settle_cut_by_the_pass_budget_defers_without_caching_a_verdict(tmp_path, repo, monkeypatch):
    """A budget-cut no-answer in settle bounds its wait by the pass budget left and unstackes: no verdict cached."""
    import types as _types
    git(repo, "checkout", "-qb", "lane/x-swarm")
    commit(repo, "x", xx="x")
    git(repo, "checkout", "-q", "main")
    main_sha = git(repo, "rev-parse", "main")
    merged = git(repo, "rev-parse", "lane/x-swarm")
    wt = tmp_path / "work" / "train-repo"
    git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
    p = M.Pass(tmp_path, {"auto": [str(repo)], "tests": {"repo": "true"}}, time.time())
    p.st["branches"] = {}
    p.deadline = time.monotonic() + 300   # a binding budget: left 300 s under landing.test_timeout_s
    calls = []
    p._test = lambda cmd, w, cap=None: (calls.append((cmd, cap)), (None, "timeout 300 s"))[1]
    p._move_main = lambda run, new: "no"
    pend = _types.SimpleNamespace(branch="lane/x-swarm", candidate="lane/x-swarm", source="lane/x-swarm", tid="x",
                                  merged=merged, sha_main=main_sha, tcmd="true", item=None, repo=str(repo), main="main", train=merged)
    run = _types.SimpleNamespace(repo=str(repo), wt=wt, base_ref="main", main="main", green={},
                                pending=[pend], approved=[pend.item], count=1, passed=[], conflicts=set())
    p.settle(run)
    assert calls and calls[-1][1] is not None and calls[-1][1] <= 300, calls   # the settle wait is bounded by the budget left
    assert run.pending == [] and pend.item in run.approved, "a budget cut unstackes instead of landing"
    assert p.st["branches"] == {}, "a budget cut caches no verdict"


def test_box_timeout_token_follows_the_test_limit(tmp_path, repo, monkeypatch):
    """The box kill must match the pass's test limit: a fixed 900 s token cut runs before their verdict."""
    from types import SimpleNamespace
    from swarm.core import settings
    from swarm.core.landing import testrun

    monkeypatch.setattr(testrun, "ROOT", repo)
    monkeypatch.setitem(settings.SETTINGS, "landing.remote_tests_cmd",
                        (["env", "BOXRUN_TIMEOUT=900", "BOXRUN_WAIT=120", "boxrun", "{dir}", "{cmd}"], ""))
    monkeypatch.setitem(settings.SETTINGS, "landing.test_timeout_s", (70, ""))
    monkeypatch.setattr(testrun.shutil, "which", lambda name: "/usr/bin/boxrun" if name == "boxrun" else None)
    seen = []
    real_run = testrun.subprocess.run

    def fake_run(argv, **kw):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout="1 passed in 0.1s\n", stderr="")

    monkeypatch.setattr(testrun.subprocess, "run", fake_run)
    try:
        testrun._run_tests_remote("python3 -m pytest tests -q", repo)
    finally:
        monkeypatch.setattr(testrun.subprocess, "run", real_run)
    assert seen, "the box command ran"
    argv = seen[0]
    assert any(a == "BOXRUN_TIMEOUT=70" for a in argv), argv
    assert not any(a.startswith("BOXRUN_TIMEOUT=900") for a in argv)


def test_runner_epilogue_only_falls_back_to_host_instead_of_a_test_failure(tmp_path, repo, monkeypatch):
    """A boxrun result with only the box-resources epilogue (no pytest/bun verdict) is a runner failure, not a cached branch test failure."""
    from types import SimpleNamespace
    from swarm.core import settings
    from swarm.core.landing import testrun

    monkeypatch.setattr(testrun, "ROOT", repo)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: False)
    monkeypatch.setattr(testrun, "_SSH", None)
    monkeypatch.setitem(settings.SETTINGS, "landing.remote_tests_cmd", (["elsewhere", "--in", "{dir}", "{cmd}"], ""))
    monkeypatch.setitem(settings.SETTINGS, "landing.test_timeout_s", (70, ""))
    monkeypatch.setattr(testrun.shutil, "which", lambda name: "/usr/bin/elsewhere" if name == "elsewhere" else None)
    host = []
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (host.append(cmd), (True, "1 passed in 0.1s"))[1])
    fake_run = lambda *a, **k: SimpleNamespace(returncode=1, stdout="box-resources mem_kb=1423764 cpu_s=0.00 t0=1700000000\n", stderr="")
    monkeypatch.setattr(testrun.subprocess, "run", fake_run)
    cmd = "python3 -m pytest tests -q"
    assert testrun._run_tests(cmd, repo) == (True, "1 passed in 0.1s")
    assert host == [cmd], "the epilogue-only runner result was not accepted and the host gave the verdict"

    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (host.append(cmd), (False, "342 passed, 1 failed in 5s; FAILED tests/test_real.py::test_real"))[1])
    fake_run = lambda *a, **k: SimpleNamespace(returncode=1, stdout="box-resources mem_kb=1423764 cpu_s=0.00 t0=1700000000\n", stderr="")
    monkeypatch.setattr(testrun.subprocess, "run", fake_run)
    ok, tail = testrun._run_tests(cmd, repo)
    assert ok is False and tail.startswith("342 passed, 1 failed in 5s") and "FAILED tests/test_real.py::test_real" in tail
    assert "runner failed: no test verdict" in tail


def test_ssh_or_sandbox_epilogue_only_also_falls_back_to_host(tmp_path, repo, monkeypatch):
    from swarm.core.landing import testrun

    monkeypatch.setattr(testrun, "_ssh_test_enabled", lambda w: False)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: True)
    host = []
    monkeypatch.setattr(testrun, "_run_tests_sandbox", lambda cmd, wt, cap=None: (False, "box-resources mem_kb=2048 cpu_s=0.00 t0=1700000000"))
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt, cap=None: (host.append(cmd), (True, "1 passed in 0.1s"))[1])
    assert testrun._run_tests("pytest -q", repo) == (True, "1 passed in 0.1s") and host == ["pytest -q"]


def test_real_pytest_and_bun_failures_keep_their_diagnostic_before_the_epilogue(tmp_path, repo, monkeypatch):
    from types import SimpleNamespace
    from swarm.core import settings
    from swarm.core.landing import testrun

    monkeypatch.setattr(testrun, "ROOT", repo)
    monkeypatch.setitem(settings.SETTINGS, "landing.remote_tests_cmd", (["elsewhere", "--in", "{dir}", "{cmd}"], ""))
    monkeypatch.setitem(settings.SETTINGS, "landing.test_timeout_s", (70, ""))
    monkeypatch.setattr(testrun.shutil, "which", lambda name: "/usr/bin/elsewhere" if name == "elsewhere" else None)
    cmd = "python3 -m pytest tests -q"

    out = "FAILED tests/test_x.py::test_x - AssertionError: nope\n1 failed, 2 passed in 0.2s\nbox-resources mem_kb=10 cpu_s=0.00 t0=1700000000\n"
    monkeypatch.setattr(testrun.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=out, stderr=""))
    assert testrun._run_tests_remote(cmd, repo) == (False, "1 failed, 2 passed in 0.2s; FAILED tests/test_x.py::test_x")

    bun = "(fail) adds numbers [0.1ms]\n 2 pass\n 1 fail\nRan 3 tests across 1 file.\nbox-resources mem_kb=10 cpu_s=0.00 t0=1700000000\n"
    monkeypatch.setattr(testrun.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=bun, stderr=""))
    ok, tail = testrun._run_tests_remote("bun test", repo)
    assert ok is False and "Ran 3 tests across 1 file." in tail and "adds numbers" in tail and "box-resources" not in tail
    assert testrun._has_test_verdict("(fail) adds numbers") and not testrun._has_test_verdict("box-resources mem_kb=1 cpu_s=0.00 t0=1")
