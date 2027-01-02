"""Wave 0 guards (12-23): requeue_once never re-queues a task whose target branch already landed or was dropped,
and an idle lane names the concrete reason it refused every queued brief.

Hermetic: temp dirs and routing config only, no network or live state.
Run: uv run --frozen python -m pytest tests/test_w0_run_guards.py -q
"""
import inspect
import os
import pathlib
import threading
import time
import types

from conftest import git, lane, mkrepo
from swarm.core import queue, settings

LANES = {
    "pub": lane(tool="opencode", model="test/pub", gateway="test", cap=1, privacy="public"),
    "any": lane(tool="opencode", model="test/any", gateway="test", cap=1, privacy="any"),
}


def _rows(root):
    try: text = (pathlib.Path(root) / "STATUS.tsv").read_text()
    except OSError: return []
    return [l.split("\t") for l in text.splitlines()]


def _task(root, tid, cwd, body="Fix the bug in foo.py.\n"):
    f = pathlib.Path(root) / "taken" / f"{tid}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{body}")
    return {"id": tid, "cwd": str(cwd), "file": f, "brief": body}


def test_requeue_once_refuses_a_landed_target(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/w0-swarm")
    (repo / "a.txt").write_text("work\n")
    git(repo, "add", "a.txt"); git(repo, "commit", "-qm", "work w0")
    git(repo, "checkout", "-q", "main"); git(repo, "merge", "-q", "--ff-only", "lane/w0-swarm")

    task = _task(root, "w0", repo)
    assert run.requeue_once(task, "fail check_failed") is True
    assert not (root / "queue" / "w0-retry.md").exists(), "a landed target must not be requeued"
    assert any(c[3] == "requeue skipped" and "landed" in c[4] for c in _rows(root)), _rows(root)


def test_requeue_once_refuses_a_dropped_target(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    (root / "dropped.tsv").write_text("lane/w1-swarm\toperator: no\n")

    task = _task(root, "w1", repo)
    assert run.requeue_once(task, "fail check_failed") is True
    assert not (root / "queue" / "w1-retry.md").exists(), "a dropped target must not be requeued"
    assert any(c[3] == "requeue skipped" and "dropped" in c[4] for c in _rows(root)), _rows(root)


def test_requeue_once_refuses_a_dropped_status_row_and_a_review_target(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    (root / "STATUS.tsv").write_text("10:00Z\tlane\tw3\tdropped\toperator: no\n")
    assert run.requeue_once(_task(root, "w3", repo), "fail check_failed") is True
    assert not (root / "queue" / "w3-retry.md").exists()

    # A dropped rv- row must NOT mark the open build target as dropped
    (root / "STATUS.tsv").write_text("10:00Z\tlane\trv-openb\tdropped\tsuperseded\n")
    assert run.target_landed_or_dropped(_task(root, "openb", repo), root) == ""

    # -rN follow-ups are distinct rounds and must NOT be treated as the landed base
    git(repo, "checkout", "-q", "-b", "lane/fixb-swarm")
    (repo / "b.txt").write_text("fix\n"); git(repo, "add", "b.txt"); git(repo, "commit", "-qm", "fix")
    git(repo, "checkout", "-q", "main"); git(repo, "merge", "-q", "--ff-only", "lane/fixb-swarm")
    assert run.target_landed_or_dropped(_task(root, "fixb-r2", repo), root) == ""

    (root / "STATUS.tsv").write_text("")
    (root / "dropped.tsv").write_text("lane/rvbase-swarm\toperator: no\n")   # an rv- job's target is the reviewed build
    assert run.requeue_once(_task(root, "rv-rvbase", repo), "fail check_failed") is True
    assert not (root / "queue" / "rv-rvbase-retry.md").exists()


def test_requeue_once_still_requeues_a_live_target(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")

    task = _task(root, "w2", repo)
    assert run.requeue_once(task, "fail check_failed") is True
    assert (root / "queue" / "w2-retry.md").exists(), "a live target must still be requeued"


def test_idle_lane_summary_names_the_refusal_reason(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    f = root / "queue" / "priv.md"
    f.write_text(f"cwd: {repo}\nlane: any\nread ~/secrets/crss_gateway.key\n")
    os.utime(f, (time.time() - 60,) * 2)

    run.running.clear(); run.pools.active.update({k: 0 for k in run.pools.active})
    assert run.take("pub") is None, "a public-only lane must refuse the private-marker brief"
    assert run.refuse_why.get("pub") == "privacy", run.refuse_why

    run.pools.look_after["pub"] = time.time() + 100
    run.dump_idle_lanes()
    import json
    idle = json.loads((root / "live" / "idle_lanes.json").read_text())
    assert idle.get("pub", {}).get("why") == "refused every queued brief (privacy)", idle
    run.refuse_why.pop("pub"); run.dump_idle_lanes()   # an empty queue refuses nothing
    assert "pub" not in json.loads((run.ROOT / "live" / "idle_lanes.json").read_text())


def test_take_clears_the_refusal_reason_when_it_starts_a_brief(swarm_stack, tmp_path):
    repo = mkrepo(tmp_path / "repo")
    stack = swarm_stack(LANES, repos={"safe": [str(repo)]})
    root, run = stack.root, stack.load("run")
    bad = root / "queue" / "bad.md"
    bad.write_text(f"cwd: {repo}\nlane: any\nread ~/secrets/crss_gateway.key\n")
    os.utime(bad, (time.time() - 60,) * 2)
    run.running.clear(); run.pools.active.update({k: 0 for k in run.pools.active})
    assert run.take("pub") is None and run.refuse_why.get("pub") == "privacy", run.refuse_why

    good = root / "queue" / "good.md"
    good.write_text(f"cwd: {repo}\nlane: any\nEdit a.py and commit it.\n")
    os.utime(good, (time.time() - 60,) * 2)
    t = run.take("pub")
    assert t and t["id"] == "good", t
    assert "pub" not in run.refuse_why, "a lane that started a brief is not idle"


def test_attempts_stuck_and_requeue_once_limits(swarm_stack):
    st = swarm_stack(LANES)
    t, run = st.root, st.load("run")
    task = {"id": "tx-cont", "cwd": "/x", "brief": "b", "opts": {}}
    (t / "out" / "tx-cont.l.log").write_text("boom: error text")
    for ln in ("deepseek", "devin", "savant", "grok"):
        run.tried.setdefault(run.base(task["id"]), set()).add(ln)
    assert run.base("a-cont-cont-retry") == "a"
    run.stuck(task, "grok", "fail rc=1", "tx-cont.l.log")
    s = (t / "STUCK.md").read_text()
    assert "`tx-cont`" in s and "4 attempts" in s and "boom" in s, s
    assert "\tstuck\t" in (t / "STATUS.tsv").read_text()
    # outage and quota states never reach the tried set: the worker branches on them before marking
    import swarm.core.worker as _w
    src = inspect.getsource(_w)
    after = src.index("pretry = _run.provider_retry(")
    assert src.index('if state == "outage"') < src.index("_run.tried.setdefault(_run.base(task", after)
    assert src.index('if state == "quota"') < src.index("_run.tried.setdefault(_run.base(task", after)
    # requeue_once: one <base>-retry.md per base; 3+ fail rows park it
    (t / "STATUS.tsv").write_text((t / "STATUS.tsv").read_text() + "00:00Z\tdeepseek\tpark1-cont\tfail rc=1\n" * 3)
    assert run.requeue_once({"id": "park1-cont"}, "fail rc=1") is False and not (t / "queue" / "park1-retry.md").exists() and "`park1-cont`" in (t / "STUCK.md").read_text()
    (t / "idle1.md").write_text("cwd: /x\nlane: any\nA previous attempt on a made no changes;\n")
    assert run.requeue_once({"id": "idle1", "cwd": "/x", "file": t / "idle1.md"}, "A previous attempt on b made no changes;") is False and "`idle1`" in (t / "STUCK.md").read_text()
    assert run.requeue_once({"id": "once1", "cwd": "/x", "brief": "b"}, "why") and run.requeue_once({"id": "once1-retry", "cwd": "/x", "brief": "b"}, "why") and not (t / "queue" / "once1-retry-retry.md").exists()


def test_dead_worker_threads_get_replaced(swarm_stack, monkeypatch):
    st = swarm_stack({"free": lane(cap=1)})
    t, run = st.root, st.load("run")
    monkeypatch.setattr(run, "time", types.SimpleNamespace(sleep=lambda s: time.sleep(0.05), time=time.time, strftime=time.strftime, gmtime=time.gmtime))

    def boom(ln):
        raise FileNotFoundError("taken/j1.md rename raced the pruner")

    monkeypatch.setattr(run, "worker", boom)
    th = threading.Thread(target=run.worker_guard, args=("free",))
    th.start(); th.join()
    assert getattr(th, "crashed", False), "the crash must be marked so serve() replaces the thread"
    assert "worker died" in (t / "STATUS.tsv").read_text()

    # serve() replaces the crashed slot and keeps one thread per cap
    started = []

    def w(ln):
        started.append(ln)
        if len(started) == 1:
            raise ValueError("crash")
        time.sleep(1)

    class Eager(threading.Thread):   # the crash is over before serve() looks, the case where it used to return
        def start(self):
            super().start(); self.join(0.5)

    monkeypatch.setattr(run, "worker", w)
    monkeypatch.setattr(run, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": Eager}))
    (t / "STATUS.tsv").unlink()
    srv = threading.Thread(target=run.serve, daemon=True)
    srv.start()
    try:
        for _ in range(300):   # poll up to 30 s: a loaded host needs more than 1 s
            if started.count("free") >= 2:
                break
            time.sleep(0.1)
        assert started.count("free") >= 2, started
    finally:
        (t / "STOP").touch()
        srv.join(timeout=10)
    assert not srv.is_alive(), "serve must return once every worker stopped"


def test_followup_landed_refuses_retry_cont_and_save_wip(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane(gateway="zen")})
    T, run = st.root, st.load("run")
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/work1-swarm")
    (repo / "f.txt").write_text("work\n"); git(repo, "add", "."); git(repo, "commit", "-qm", "work")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge work", "lane/work1-swarm")

    retry = T / "queue" / "work1-retry.md"
    assert run.queue_brief(retry, f"cwd: {repo}\nlane: any\nRetry the work.\n") is False and not retry.exists(), "no retry for a landed task"
    cont = T / "queue" / "work1-cont.md"
    assert run.queue_brief(cont, f"cwd: {repo}\nlane: any\nContinue the work.\n") is False and not cont.exists(), "no continuation either"
    assert run.requeue_once({"id": "work1", "cwd": str(repo), "brief": "Do the work.\n"}, "try again") and not (T / "queue" / "work1-retry.md").exists()
    task = {"id": "work1", "cwd": str(repo), "brief": "Do the work.\n", "opts": {}, "file": T / "taken" / "work1.md"}
    run.save_wip("free", task, (str(repo), str(repo), "lane/work1-swarm", git(repo, "rev-parse", "main^1").strip()), "timed out, continue", None)
    assert not (T / "queue" / "work1-cont.md").exists(), "save_wip queues no -cont for a landed task"

    git(repo, "checkout", "-q", "-b", "lane/open1-swarm", "main")
    (repo / "g.txt").write_text("open\n"); git(repo, "add", "."); git(repo, "commit", "-qm", "open"); git(repo, "checkout", "-q", "main")
    assert run.queue_brief(T / "queue" / "open1-retry.md", f"cwd: {repo}\nlane: any\nRetry.\n") and (T / "queue" / "open1-retry.md").exists(), "unlanded work still queues"


def test_stall_limits_and_notes(swarm_stack):
    run = swarm_stack(LANES).load("run")
    assert run.stall_s("x") == 300 and run.stall_s("x", "grok") == 300 and run.stall_s("x", "claude") == 300
    assert run.stall_s("x", "devin") is None, "devin is silent until it ends: the time limit bounds it, not a log-silence stall"
    assert run.stall_s("rv-x") == 900 and run.stall_s("rv-x", "devin") is None
    assert run.stall_s("sec-x") == 900 and run.stall_s("hunt-x") == 900, "sec-/hunt- sweeps run long and print only at the end"
    assert run.stall_note(300) == "stalled-5min-no-output" and run.stall_note(900) == "stalled-15min-no-output"


def test_stuck_s_minutes_since_last_success(swarm_stack, monkeypatch):
    st = swarm_stack({"deepseek": lane()})
    T, run = st.root, st.load("run")
    now = 12 * 60   # 12:00Z
    f = T / "STATUS.tsv"

    f.write_text("11:00Z\tdeepseek\ta\tok\tx\n11:55Z\tdevin\tb\tfail rc=1\tx\n11:58Z\tx\ty\tok, starts resumed\tz\n11:57Z\tsavant\tc\tok\tx\n")
    assert run.stuck_s(now) == 3 and run.stuck_s(now) <= 30          # recent exact ok -> not stuck

    f.write_text("11:29Z\tsavant\tc\tok\tx\n11:40Z\tx\ty\tstart\tz\n11:59Z\tx\ty\tfail rc=-9\tz\n")
    assert run.stuck_s(now) == 31 and run.stuck_s(now) > 30          # none for 31 min -> stuck

    f.write_text("11:40Z\tsavant\tc\tok\tx\n11:55Z\tx\ty\treviewed\tverdict=land\n11:59Z\tx\ty\tfail rc=-9\tz\n")
    assert run.stuck_s(now) == 5 and run.stuck_s(now) <= 30           # a reviewed rv is a success too

    f.write_text("23:50Z\tsavant\tc\tok\tx\n")
    assert run.stuck_s(10) == 20                                      # midnight wrap

    f.write_text("11:00Z\tx\ty\tstart\tz\n")
    assert run.stuck_s(now) == float("inf")                           # no ok row at all -> stuck

    f.write_text("10:00Z\tx\ty\tstart\tz\n" * 60_000 + "11:58Z\tx\ty\tok\tz\n11:59Z\tx\ty\tstart\tz\n")
    read, line = [], run.sr._line
    monkeypatch.setattr(run.sr, "_line", lambda t: read.append(t) or line(t))
    assert run.stuck_s(now) == 2 and len(read) == 2, "stops at the newest success: take() asks per brief and lane under the start lock"

    f.unlink()
    assert run.stuck_s(now) == float("inf")                           # no file -> stuck


def test_a_landed_brief_and_its_continuation_are_both_skipped(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/done2-swarm"); git(repo, "commit", "-q", "--allow-empty", "-m", "done2")
    git(repo, "checkout", "-q", "main"); git(repo, "merge", "-q", "--no-ff", "-m", "merge", "lane/done2-swarm")
    (root / "landed.txt").write_text("lane/done2-swarm\n")
    for at, name in ((1, "done2"), (2, "done2-cont")):   # the original is older; on a tie the folder's order decides which is read first
        f = root / "queue" / f"{name}.md"; f.write_text(f"cwd: {repo}\nlane: any\ndo it\n"); os.utime(f, (at, at))
    assert run.take("any") is None, "neither a landed brief nor its continuation starts"
    rows = _rows(root)
    assert any(c[2] == "done2" and c[3] == "skipped" for c in rows), rows
    assert any(c[2] == "done2-cont" and c[3] == "skipped" and "target already landed" in c[4] for c in rows), rows


def test_cont_chain_parks_at_three_and_restart_stops_do_not_count(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(run, "_post_stuck", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(run._execute, "_post_stuck", lambda *a, **k: None, raising=False)

    def timed_out(tid):
        wt = root / "work" / tid
        git(repo, "worktree", "add", "-q", "-b", f"lane/{tid}-swarm", str(wt))
        (wt / "wip.txt").write_text("partial\n")
        task = _task(root, tid, repo)
        run.save_wip("any", task, (str(repo), str(wt), f"lane/{tid}-swarm", git(repo, "rev-parse", "HEAD").strip()), "timed out, continue")
        return (root / "queue" / f"{tid}-cont.md").exists()

    assert timed_out("c-cont-cont") is True
    assert timed_out("d-cont-cont-cont") is False, "a fourth continuation would loop for ever and keep spending"
    assert (root / "queue-parked" / "d-cont-cont-cont.md").exists()
    (root / "STATUS.tsv").write_text("".join(f"00:00Z\tany\te{'-cont' * k}\tstopped\trequeued\t-\t-\n" for k in range(3)))
    assert timed_out("e-cont-cont-cont") is True, "stops caused by our own restarts are not failures"


def test_a_stray_commit_on_a_detached_job_worktree_is_kept_when_the_branch_is_restored(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    task = {"id": "stray", "cwd": str(repo), "brief": "x\n", "opts": {}}
    _cwd, tree = run.worktree(task)
    git(tree[1], "checkout", "-q", "--detach")
    git(tree[1], "commit", "-q", "--allow-empty", "-m", "only here")
    head = git(tree[1], "rev-parse", "HEAD").strip()
    run.worktree(task)
    assert git(tree[1], "rev-parse", "--abbrev-ref", "HEAD").strip() == "lane/stray-swarm"
    assert git(repo, "rev-parse", f"refs/swarm-left/stray-{head[:12]}").strip() == head


def test_low_disk_holds_the_job_and_only_a_really_full_disk_is_a_host_fault(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    usage = lambda free: lambda p: types.SimpleNamespace(total=100, used=100 - free, free=free)
    log = root / "out" / "d.log"
    log.write_text("step\nOSError: [Errno 28] No space left on device\n")
    monkeypatch.setattr(run.shutil, "disk_usage", usage(1))
    assert run.run("any", {"id": "held-1", "cwd": str(tmp_path)}) == ("held: disk", "-", "-")
    assert run.host_fault("fail rc=1", "d.log") is True, "no attempt is charged to the brief"
    monkeypatch.setattr(run.shutil, "disk_usage", usage(50))
    assert run.host_fault("fail rc=1", "d.log") is False, "a job that writes about full disks is not a full disk"


def test_a_taken_session_name_is_never_spawned_or_reaped(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    run.CRSS = str(fake_bin.add("crss", """case "$1" in ls) echo '[{"name": "owner-1"}]';; esac"""))
    task = {"id": "taken-1", "cwd": str(mkrepo(tmp_path / "repo")), "brief": "x", "opts": {"session": "owner-1"}}
    state, _got, _log = run.run_session("any", task, None, "x", 60, "owner-1")
    assert state == "stopped"
    assert "spawn" not in fake_bin.calls() and "reap" not in fake_bin.calls(), "that session is someone's live work"


def test_a_taken_session_name_from_another_cwd_spawns_under_a_fresh_suffix(swarm_stack, tmp_path, fake_bin, monkeypatch):
    stack = swarm_stack(LANES); run = stack.load("run")
    repo = mkrepo(tmp_path / "repo"); other = mkrepo(tmp_path / "other"); out = tmp_path / "done.md"; out.write_text("done\n")
    run.CRSS = str(fake_bin.add("crss", f"""case "$1" in ls) printf '[{{"name":"owner-1","dir":"%s"}}]' {other};; esac"""))
    task = {"id": "t1", "cwd": str(repo), "brief": "x", "t_start": 1.0, "opts": {"session": "owner-1", "output": str(out)}}
    state, _got, _log = run.run_session("any", task, None, "x", 60, "owner-1")
    assert state == "ok"
    calls = fake_bin.calls()
    from swarm import cli
    monkeypatch.setattr(cli, "ROOT", stack.root)
    assert cli.session_of("t1") == "owner-1-t1"
    assert "spawn owner-1-t1 " in calls and "reap owner-1-t1 --force" in calls and "reap owner-1 --force" not in calls
    run.CRSS = str(fake_bin.add("crss", f"""case "$1" in ls) printf '[{{"name":"owner-1","dir":"%s"}}]' {repo};; esac"""))
    before = fake_bin.calls()
    state, _got, _log = run.run_session("any", task, None, "x", 60, "owner-1")
    assert state == "stopped" and not [l for l in fake_bin.calls()[len(before):].splitlines() if l.startswith(("spawn", "reap"))]
    assert cli.session_of("t1") is None


def test_a_private_report_in_the_diff_is_seen(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    run = stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    tree = (str(repo), str(repo), None, git(repo, "rev-parse", "HEAD").strip())
    assert not run.priv_report_in_tree(tree)
    (repo / "priv_reports").mkdir(); (repo / "priv_reports" / "x.md").write_text("r\n")
    assert run.priv_report_in_tree(tree), "untracked"
    git(repo, "add", "-f", "priv_reports/x.md"); git(repo, "commit", "-qm", "rep")
    assert run.priv_report_in_tree(tree), "committed"
    after = (str(repo), str(repo), None, git(repo, "rev-parse", "HEAD").strip())
    git(repo, "rm", "-q", "priv_reports/x.md"); git(repo, "commit", "-qm", "drop")
    assert not run.priv_report_in_tree(after), "a deletion is not a leak"


def test_a_job_is_not_told_to_commit_a_private_report(swarm_stack):
    run = swarm_stack(LANES).load("run")
    tree = ("/r", "/r/work/x", "lane/x-swarm", "HEAD")
    assert "must commit its report" in run.report_commit_line(tree, "write docs/REPORT.md")
    line = run.report_commit_line(tree, "write /srv/a/priv_reports/x.md")
    assert "no commit in this worktree" in line and "must commit its report" not in line


def test_a_private_report_is_saved_and_dropped_and_the_other_commits_stay(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    run = stack.load("run")
    from swarm.core import worker
    monkeypatch.setattr(worker._config, "site_path", lambda key: tmp_path / "ledger" / "priv_reports")
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    tree = (str(repo), str(repo), None, base)
    (repo / "priv_reports" / "B").mkdir(parents=True); (repo / "priv_reports" / "B" / "x.md").write_text("found\n")
    (repo / "code.py").write_text("x = 1\n")
    git(repo, "add", "-f", "code.py", "priv_reports/B/x.md"); git(repo, "commit", "-qm", "fix and report")
    (repo / "priv_reports" / "y.md").write_text("only\n")
    git(repo, "add", "-f", "priv_reports/y.md"); git(repo, "commit", "-qm", "report only")
    (repo / "priv_reports" / "z.md").write_text("untracked\n"); (repo / "wip.py").write_text("y = 2\n")
    assert run.drop_report(tree, "j1", None, 0)
    assert git(repo, "log", "--format=%s", f"{base}..HEAD").split("\n")[0].strip() == "fix and report"
    assert git(repo, "log", "--format=", "--name-only", f"{base}..HEAD").split() == ["code.py"]
    assert (repo / "wip.py").is_file() and not (repo / "priv_reports" / "z.md").exists()
    saved = tmp_path / "ledger" / "priv_reports"
    assert [(saved / n).read_text() for n in ("B/x.md", "y.md", "z.md")] == ["found\n", "only\n", "untracked\n"]


def test_a_dropped_report_goes_to_output_and_never_overwrites_another(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    run = stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    tree = (str(repo), str(repo), None, git(repo, "rev-parse", "HEAD").strip())
    out = tmp_path / "ledger" / "priv_reports" / "x.md"
    out.parent.mkdir(parents=True); out.write_text("older\n")
    (repo / "priv_reports").mkdir(); (repo / "priv_reports" / "x.md").write_text("new\n")
    assert run.drop_report(tree, "j2", str(out), time.time() + 60)
    assert out.read_text() == "older\n" and (out.parent / "j2-x.md").read_text() == "new\n"


def test_the_prompt_names_the_exact_output_path(swarm_stack, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "privacy.markers", ({"private-folder": r"/agents/[^/\s]+/private\b"}, ""))
    run = swarm_stack(LANES).load("run")
    tree = ("/r", "/r/work/x", "lane/x-swarm", "HEAD")
    say = lambda out: run.job_prompt("task", "/r", tree, 3600, False, "Write the report to the output path.", output=out)
    assert "/srv/owner/R.md: write the file only there" in say("/srv/owner/R.md") and "reports/R.md" not in say("/srv/owner/R.md")
    for inside in ("docs/R.md", "/r/docs/R.md", "/r/work/x/docs/R.md"):
        assert "is /r/work/x/docs/R.md:" in say(inside), inside
    assert "no commit" in say("~/memory/agents/me/private/R.md")
    private = say("/srv/a/priv_reports/R.md")
    assert "no commit in this worktree" in private and "/srv/a/priv_reports/R.md" in private and "git add -f` in" not in private


def test_a_tier_fallback_keeps_the_first_box_attempts_files(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    run.R.setdefault("sandbox", {}).update(run_timeout_s=60, provider=["agent37"])
    run.R.setdefault("limits", {})["job_mem_max"] = "2G"
    run.R["agent37"] = {"pool_max": 2}
    a37 = run.sandbox_a37
    monkeypatch.setattr(run.sandbox, "prepare", lambda *a, **k: None)
    monkeypatch.setattr(a37, "available", lambda: True)
    monkeypatch.setattr(a37, "create", lambda *a, **k: "box")
    for n in ("release", "delete", "watch"):
        monkeypatch.setattr(a37, n, lambda *a, **k: None)
    kept = []

    def run_job(*a, **k):
        kept.append((repo / "kept.txt").exists()); (repo / "kept.txt").unlink(missing_ok=True)
        return 0, "box log", b"", []

    monkeypatch.setattr(run.sandbox, "run_job", run_job)
    for jid, extra in (("tier-resume", {"_tier_resume": True}), ("tier-reset", {})):
        (repo / "kept.txt").write_text("from the first attempt\n")
        task = {"id": jid, "cwd": str(repo), "brief": "x\n", "opts": {"where": "sandbox", "run": "true"}, **extra}
        run.sandbox_once("any", task, (str(repo), str(repo), "lane/x", base), root / "out" / f"{jid}.log", False, only=["agent37"])
    assert kept == [True, False], "a 429 fallback resumes the attempt; an ordinary retry starts clean"


def test_host_run_guard_points_repo_paths_and_fails_on_main_checkout_edit(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    (repo / "index.html").write_text("base\n")
    git(repo, "add", "index.html"); git(repo, "commit", "-qm", "add index")
    wt = tmp_path / "work" / "host1"
    brief = f"edit {repo}/index.html\nwrite ~/ledger/report.md\n"
    rewritten = run.rewrite_brief_paths(brief, str(repo), str(wt))
    assert f"{wt}/index.html" in rewritten and f"{repo}/index.html" not in rewritten
    assert "~/ledger/report.md" in rewritten, "outputs outside any repo must stay unchanged"

    head = git(repo, "rev-parse", "HEAD").strip()
    (root / "out" / "host1.any.log").write_text(f"edit {repo}/index.html\n")
    task = {"id": "host1", "lane": "any", "cwd": str(repo), "brief": brief, "opts": {},
            "file": root / "taken" / "host1.md", "shared": str(repo), "shared_head": head,
            "shared_state": run.shared_snapshot(str(repo)), "parked_cont": True}
    (repo / "index.html").write_text("edited in main checkout\n")
    marker = run.stray_shared_change(task, "host1.any.log")
    assert marker.startswith("tracked=") and "index.html" in marker

    log = root / "out" / "others.any.log"
    for said, mine in ((f"$ cat {repo}/index.html\n", False), (f"read {repo}\nedit index.html\n", False), (f"edit {repo}/index.html.bak\n", False),
                       (f"$ cd {repo} && sed -i s/a/b/ index.html\n", True), (f"$ echo x > {repo}/index.html\n", True),
                       (f"$ cp {repo}/index.html /tmp/x\n", False), (f"$ cp /tmp/x {repo}/index.html\n", True), (f"$ patch -p1 < {repo}/index.html\n", False),
                       (f"Update({repo}/index.html)\n", True), (f'{{"path":"{repo}/index.html","kind":"update"}}\n', True)):
        log.write_text(said)
        assert bool(run.stray_shared_change(task, log.name)) is mine, f"another session's edit is not this job's: {said}"
    monkeypatch.setattr(run._worktree, "stray_shared_commit", lambda *a: ("a" * 40, 1))
    clean = {**task, "shared_state": run.shared_snapshot(str(repo))}
    assert run.stray_shared_change(clean, log.name).startswith("commits=")
    assert not run.stray_shared_change({**clean, "id": "land-x"}, log.name), "a landing job's commit is its work"
    assert not run.stray_shared_change({**clean, "id": "landhost-x"}, log.name), "a landhost job's commit is its work"
    monkeypatch.undo()
    log.write_text(f"edit {repo}/index.html\n")
    assert not run.stray_shared_change({**task, "shared_state": run.shared_snapshot(str(repo))}, log.name), "dirty before the job and unchanged since"

    seen = []
    monkeypatch.setattr(run._execute, "close_job", lambda *a, **k: (seen.append(a[2]), (None, a[2]))[1])
    monkeypatch.setattr(run.pools, "boost_failure", lambda *a, **k: None)
    run.pools.active.update({k: 0 for k in run.pools.active}); run.pools.active["any"] = 1
    run._finish("any", task, "ok", "no-change", "host1.any.log", time.time(), slot_release=False)
    assert seen == ["fail shared-checkout"], seen
    assert any("fail shared-checkout" in "\t".join(r) for r in _rows(root)), _rows(root)


def test_landing_jobs_own_shared_checkout_edits_and_workers_are_told_their_worktree(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    (repo / "index.html").write_text("base\n")
    git(repo, "add", "index.html"); git(repo, "commit", "-qm", "add index")
    wt = tmp_path / "work" / "landhost-x"
    head = git(repo, "rev-parse", "HEAD").strip()
    task = {"id": "landhost-x", "lane": "any", "cwd": str(repo), "brief": "x\n", "opts": {},
            "file": root / "taken" / "landhost-x.md", "shared": str(repo), "shared_head": head,
            "shared_state": run.shared_snapshot(str(repo))}
    (root / "out").mkdir(exist_ok=True)
    log = root / "out" / "landhost-x.any.log"
    log.write_text(f"edit {repo}/index.html\n")
    (repo / "index.html").write_text("merged in the shared checkout\n")
    assert run.stray_shared_change(task, log.name) == "", "a landhost job merges into the shared checkout by design"
    assert run.stray_shared_change({**task, "id": "land-x"}, log.name) == "", "a land job merges into the shared checkout by design"
    assert run.stray_shared_change({**task, "id": "host1"}, log.name) == "tracked=index.html", "an ordinary job's shared edit still fails"
    line = run.frame_context(str(wt), (str(repo), str(wt), "lane/x-swarm"))
    assert str(wt) in line and str(repo) in line and "edit and commit files only there" in line


def test_a_job_started_while_another_ends_stays_in_the_live_list(monkeypatch):
    from swarm.core import worker
    ended, kept, late = object(), object(), object()
    starts = []

    class SlowList(list):
        def __iter__(self):
            for x in list.__iter__(self):
                if not starts:
                    starts.append(threading.Thread(target=worker.track, args=((late, "", "", ""),)))
                    starts[0].start(); starts[0].join(0.2)
                yield x

    monkeypatch.setattr(worker, "live", SlowList([(ended, "", "", ""), (kept, "", "", "")]))
    worker.untrack(ended)
    starts[0].join(5)
    assert [x[0] for x in list.__iter__(worker.live)] == [kept, late]


def env_with(rows, tmp_path, ledger_files=None):
    root = tmp_path / "gateroot"
    return types.SimpleNamespace(ROOT=root, LEDGER=tmp_path / "gateledger",
                                 sw=types.SimpleNamespace(status_rows=lambda hours: rows))


def test_noop_last_attempt_blocks_unchanged_row(tmp_path, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "site.asks_file", ("ASKS.md", ""))
    monkeypatch.setenv("CRSS_SESSION", "desk-coord")
    rows = [["2026-12-25T10:00Z", "free", "fx-731-recap-1226", "noop", "no-change"]]
    env = env_with(rows, tmp_path)
    env.LEDGER = tmp_path / "ledger"
    env.LEDGER.mkdir()
    why = queue.ask_step_blocked("731", "731 | 2026-12-25 | recap | desk-coord | - | OPEN | ev | next", env=env)
    assert why and "noop" in why, why
    (env.LEDGER / "ASKS.md").write_text("x")
    time.sleep(0.01)
    os.utime(env.LEDGER / "ASKS.md", (time.time() + 100,) * 2)
    assert queue.ask_step_blocked("731", "731 | 2026-12-25 | recap | desk-coord | - | OPEN | ev | next", env=env) == ""


def test_other_owner_blocks(tmp_path, monkeypatch):
    monkeypatch.setenv("CRSS_SESSION", "desk-coord")
    env = env_with([], tmp_path)
    why = queue.ask_step_blocked("731", "731 | 2026-12-25 | recap | desk-lander | - | OPEN | ev | next", env=env)
    assert why and "desk-lander" in why, why
    assert queue.ask_step_blocked("731", "731 | 2026-12-25 | recap | desk-coord | - | OPEN | ev | next", env=env) == ""


def test_owner_is_cell_3_not_owed_by(tmp_path, monkeypatch):
    """ASKS.md columns: id | date | words | owner | owed-by | state | evidence | next check"""
    monkeypatch.setenv("CRSS_SESSION", "desk-coord")
    line = "731 | 2026-12-25 | recap | desk-coord | desk-lander | OPEN | ev | next"
    assert queue.ask_step_blocked("731", line, env=env_with([], tmp_path)) == ""


def test_shared_snapshot_names_only_untracked_files_the_job_wrote(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    (repo / "index.html").write_text("base\n")
    git(repo, "add", "index.html"); git(repo, "commit", "-qm", "add index")
    head = git(repo, "rev-parse", "HEAD").strip()
    task = {"id": "host2", "lane": "any", "cwd": str(repo), "brief": "x\n", "opts": {},
            "file": root / "taken" / "host2.md", "shared": str(repo), "shared_head": head,
            "shared_state": run.shared_snapshot(str(repo)), "parked_cont": True}
    (root / "out").mkdir(exist_ok=True)
    log = root / "out" / "host2.any.log"
    log.write_text(f"write {repo}/new.txt\n")
    (repo / "new.txt").write_text("written by the job\n")
    marker = run.stray_shared_change(task, log.name)
    assert marker == "untracked=new.txt", "a stray new file is a warning, told apart from an edit"
    (repo / "index.html").write_text("edited\n"); log.write_text(f"write {repo}/new.txt\nwrite {repo}/index.html\n")
    assert run.stray_shared_change(task, log.name) == "tracked=index.html", "an edit still fails the job"
    git(repo, "checkout", "-q", "index.html")
    (repo / "new.txt").unlink()
    other = root / "out" / "other.any.log"
    other.write_text("another session was busy\n")
    (repo / "other.txt").write_text("written by another session\n")
    assert run.stray_shared_change(task, other.name) == "", "another session's new file is not this job's write"


def test_shared_snapshot_does_not_read_untracked_file_contents(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    (repo / "index.html").write_text("base\n")
    git(repo, "add", "index.html"); git(repo, "commit", "-qm", "add index")
    (repo / "many.txt").write_text("x\n")
    orig = pathlib.Path.read_bytes
    def guarded(self):
        if self.name == "many.txt": raise AssertionError("read an untracked file's contents")
        return orig(self)
    monkeypatch.setattr(pathlib.Path, "read_bytes", guarded)
    snap = run.shared_snapshot(str(repo))
    assert snap["many.txt"].startswith("new:") and "many.txt" in snap
    monkeypatch.undo()

    (repo / "many.txt").write_text("before job\n")
    head = git(repo, "rev-parse", "HEAD").strip()
    task = {"id": "host3", "lane": "any", "cwd": str(repo), "brief": "x\n", "opts": {},
            "file": root / "taken" / "host3.md", "shared": str(repo), "shared_head": head,
            "shared_state": run.shared_snapshot(str(repo)), "parked_cont": True}
    git(repo, "add", "many.txt"); git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "the job committed it")
    log = root / "out" / "host3.any.log"; log.write_text(f"write {repo}/many.txt\ngit add {repo}/many.txt\n")
    assert run.stray_shared_change(task, log.name) == "tracked=many.txt", "a committed untracked file is still a tracked change"

    (repo / "gone.txt").write_text("deleted by the job\n")
    task["shared_state"] = run.shared_snapshot(str(repo)); (repo / "gone.txt").unlink()
    log.write_text(f"rm {repo}/gone.txt\n")
    assert run.stray_shared_change(task, log.name) == "untracked=gone.txt", "deleting an untracked file stays a warning"


def test_an_index_only_private_report_is_saved_and_dropped(swarm_stack, tmp_path, monkeypatch):
    run = swarm_stack(LANES).load("run")
    from swarm.core import worker
    monkeypatch.setattr(worker._config, "site_path", lambda key: tmp_path / "ledger" / "priv_reports")
    repo = mkrepo(tmp_path / "repo")
    tree = (str(repo), str(repo), None, git(repo, "rev-parse", "HEAD").strip())
    (repo / "priv_reports" / "B").mkdir(parents=True); (repo / "priv_reports" / "B" / "x.md").write_text("staged\n")
    git(repo, "add", "-f", "priv_reports/B/x.md")
    (repo / "priv_reports" / "B" / "x.md").unlink()
    assert run.drop_report(tree, "j3", None, 0)
    assert (tmp_path / "ledger" / "priv_reports" / "B" / "x.md").read_text() == "staged\n"
    assert not git(repo, "diff", "--cached", "--name-only").strip()
    assert not (repo / "priv_reports" / "B" / "x.md").exists()


def test_a_fresh_named_output_does_not_swallow_a_distinct_report(swarm_stack, tmp_path, monkeypatch):
    run = swarm_stack(LANES).load("run")
    repo = mkrepo(tmp_path / "repo")
    tree = (str(repo), str(repo), None, git(repo, "rev-parse", "HEAD").strip())
    out = tmp_path / "ledger" / "priv_reports" / "x.md"
    out.parent.mkdir(parents=True); out.write_text("older\n")
    (repo / "priv_reports").mkdir(); (repo / "priv_reports" / "x.md").write_text("new\n")
    assert run.drop_report(tree, "j4", str(out), 0)
    assert out.read_text() == "older\n" and (out.parent / "j4-x.md").read_text() == "new\n"


def test_dropping_a_report_keeps_unrelated_staged_work(swarm_stack, tmp_path):
    run = swarm_stack(LANES).load("run")
    repo = mkrepo(tmp_path / "repo")
    tree = (str(repo), str(repo), None, git(repo, "rev-parse", "HEAD").strip())
    (repo / "priv_reports").mkdir(); (repo / "priv_reports" / "x.md").write_text("report\n")
    (repo / "wip.py").write_text("y = 2\n")
    git(repo, "add", "-f", "priv_reports/x.md", "wip.py")
    assert run.drop_report(tree, "j5", None, 0)
    assert "wip.py" in git(repo, "diff", "--cached", "--name-only").split()
    assert (repo / "wip.py").read_text() == "y = 2\n"
