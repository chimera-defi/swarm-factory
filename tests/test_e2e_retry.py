"""End-to-end retries, restarts and queue hygiene for the swarm rewrite, run against today's code.

Hermetic: temporary dirs and routing config only, fake executables first on PATH, no network, no live
state, no real crss/bus/notify/systemctl calls. Each test drives the real entry points (run.take,
run.worker, run.on_term, ops_loop.groom, run.recover_taken) with a fake lane command.
"""
import contextlib
import datetime as dt
import os
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time
import types

import pytest

from conftest import git, healthy_host, lane, mkrepo, point_root
from fixtures_retry import boot, fake_opencode, put_brief, rows_for, states, worker_once

LANES = {
    "laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any"),
    "laneB": lane(tool="opencode", model="test/b", gateway="test", cap=1, privacy="any"),
}


def _stream_error(model_id):
    return ('echo \'timestamp=2026-01-01T00:00:00.000Z level=ERROR message="stream error" '
            f'providerID="test" modelID="{model_id}" error="model_reply_empty"\'\nexit 1\n')


def test_failure_timeout_ratelimit_and_attempt_cap_end_in_the_right_place(swarm_stack, tmp_path,
                                                                          fake_bin):
    # timeout (rc=124) with dirty work: WIP is saved as <id>-cont.md, the original goes to done/
    stack = swarm_stack(LANES, tuning={"max_attempts": 2})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo x > wip.txt\nexit 124\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "t-timeout", repo, "Fix the bug in foo.py and commit it.")
    worker_once(run, root, "laneA")
    assert (root / "queue" / "t-timeout-cont.md").exists(), "timeout must save WIP as a -cont"
    assert (root / "done" / "t-timeout.md").exists() and not (root / "queue" / "t-timeout.md").exists()
    assert "WIP committed" in states(run, "t-timeout")

    # plain failure (rc=1, clean tree): requeued unchanged for another lane, the lane is marked tried
    stack = swarm_stack(LANES, tuning={"max_attempts": 2})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "exit 1\n")
    put_brief(root / "queue", "t-fail", repo, "Fix the bug in foo.py and commit it.")
    worker_once(run, root, "laneA")
    assert (root / "queue" / "t-fail.md").exists(), "a plain failure must requeue the brief unchanged"
    assert not (root / "queue" / "t-fail-cont.md").exists() and not (root / "queue" / "t-fail-retry.md").exists()
    assert run.tried.get("t-fail") == {"laneA"}, "the lane that failed must be remembered"

    # provider rate limit (opencode stream error): requeued unchanged, a graceful stopped row, the provider paused
    stack = swarm_stack(LANES, tuning={"max_attempts": 2})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, _stream_error("a"))
    put_brief(root / "queue", "t-prov", repo, "Fix the bug in foo.py and commit it.")
    worker_once(run, root, "laneA")
    assert (root / "queue" / "t-prov.md").exists(), "a provider rate limit must requeue the brief unchanged"
    assert not (root / "queue" / "t-prov-cont.md").exists()
    assert any(c[3] == "stopped" and "provider-retry" in c[4] for c in rows_for(run, "t-prov")), states(run, "t-prov")
    assert run.pools.paused.get("test", 0) > time.time(), "the provider must be paused after a rate limit"

    # attempt cap: a lane already failed it (STATUS), the next lane reaches max_attempts -> STUCK, not a loop
    stack = swarm_stack(LANES, tuning={"max_attempts": 2})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "exit 1\n")
    put_brief(root / "queue", "t-cap", repo, "Fix the bug in foo.py and commit it.")
    (root / "STATUS.tsv").write_text("00:00Z\tlaneA\tt-cap\tfail rc=1\tx\n")
    run.load_tried()
    worker_once(run, root, "laneB")
    assert "stuck" in states(run, "t-cap"), states(run, "t-cap")
    assert (root / "done" / "t-cap.md").exists() and not (root / "queue" / "t-cap.md").exists()
    assert "`t-cap`" in (root / "STUCK.md").read_text(), "the attempt cap must park the brief in STUCK.md, not loop"

    # fewer lanes than max_attempts: the only lane failed it, so nothing is left to wait for
    stack = swarm_stack({"laneA": LANES["laneA"]}, tuning={"max_attempts": 4})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "exit 1\n")
    put_brief(root / "queue", "t-only", repo, "Fix the bug in foo.py and commit it.")
    worker_once(run, root, "laneA")
    assert "stuck" in states(run, "t-only") and not (root / "queue" / "t-only.md").exists(), states(run, "t-only")

    # a lane outside the build order has not tried it yet: it keeps waiting for that lane
    stack = swarm_stack(LANES, tuning={"max_attempts": 4}, kinds={"build": ["laneA"]})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "exit 1\n")
    put_brief(root / "queue", "t-other", repo, "Fix the bug in foo.py and commit it.")
    worker_once(run, root, "laneA")
    assert "stuck" not in states(run, "t-other") and (root / "queue" / "t-other.md").exists(), states(run, "t-other")


def test_plain_failure_revises_the_brief_with_the_failure_before_retry(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES, tuning={"max_attempts": 4})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo 'boom: parser.py line 3' >&2\nexit 1\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "t-rev", repo, "Fix the bug in foo.py and commit it.")
    worker_once(run, root, "laneA")
    text = (root / "queue" / "t-rev.md").read_text()
    assert "Fix the bug in foo.py and commit it." in text, "the brief's own text stays"
    assert "Previous attempt on laneA failed (fail rc=1): boom: parser.py line 3" in text, text


def test_stop_saves_wip_even_for_a_young_host_job(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    wt = root / "work" / "s-young"
    git(repo, "worktree", "add", "-q", "-b", "lane/s-young-swarm", str(wt))
    (wt / "wip.txt").write_text("partial work\n")
    taken = root / "taken" / "s-young.md"
    taken.write_text(f"cwd: {repo}\nlane: any\nFix the bug.\n")
    run.stop_job("laneA", {"id": "s-young", "cwd": str(repo), "brief": "Fix the bug.", "file": taken,
                           "t_start": time.time()}, (str(repo), str(wt), "lane/s-young-swarm", base))
    assert git(wt, "status", "--porcelain") == "" and git(wt, "log", "-1", "--format=%s").startswith("WIP")
    assert (root / "queue" / "s-young-cont.md").exists()


def test_sigterm_job_is_saved_and_stopped_not_filed_as_killed_sigterm(swarm_stack, tmp_path, fake_bin):
    """An outside SIGTERM to the job (rc=-15) is a stop, not a lane failure: WIP committed, one -cont queued, a stopped row,
    never a fail rc=-15 / killed_sigterm row. A second stop (the on_term race) adds no duplicate row."""
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "trap 'touch \"$SWARM_ROOT/STOP\"; trap - TERM; kill -TERM $$' TERM\necho partial > wip.txt\nkill -TERM $$\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "t-sig", repo, "Fix the bug in foo.py and commit it.")
    worker_once(run, root, "laneA")
    rows = rows_for(run, "t-sig")
    assert not [c for c in rows if c[3].startswith("fail")], rows
    assert any(c[3] == "stopped" and "cont queued" in c[4] for c in rows), rows
    wt = root / "work" / "t-sig"
    assert not wt.exists(), "a stopped job's clean, committed worktree goes at once"
    assert git(repo, "log", "-1", "--format=%s", "lane/t-sig-swarm").startswith("WIP")
    assert (root / "queue" / "t-sig-cont.md").exists() and (root / "done" / "t-sig.md").exists()
    assert "t-sig" not in run.tried, "an outside SIGTERM must not charge the lane"
    twice = root / "taken" / "t-sig2.md"; twice.write_text(f"cwd: {repo}\nlane: any\nFix the bug.\n")
    task2 = {"id": "t-sig2", "cwd": str(repo), "brief": "Fix the bug.", "file": twice, "t_start": time.time()}
    run.stop_job("laneA", task2, None); run.stop_job("laneA", task2, None)
    assert len([c for c in rows_for(run, "t-sig2") if c[3] == "stopped"]) == 1, "the on_term race must not write a second stop"


def test_service_stop_saves_uncommitted_work_and_requeues_once(swarm_stack, tmp_path, fake_bin, monkeypatch):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    wt = root / "work" / "s-stop"
    git(repo, "worktree", "add", "-q", "-b", "lane/s-stop-swarm", str(wt))
    (wt / "wip.txt").write_text("partial work\n")
    taken = root / "taken" / "s-stop.md"
    taken.write_text(f"cwd: {repo}\nlane: any\nFix the bug in foo.py and commit it.\n")
    proc = subprocess.Popen(["sleep", "60"])
    run.live.append((proc, "laneA",
                     {"id": "s-stop", "cwd": str(repo), "brief": "Fix the bug.", "file": taken,
                      "t_start": time.time() - 120},
                     (str(repo), str(wt), "lane/s-stop-swarm", base)))
    monkeypatch.setattr(run.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
    try:
        run.on_term(15, None); run._execute.stop_all()   # the real service stop
    except SystemExit:
        pass
    finally:
        proc.kill()
        proc.wait()

    assert (wt / "wip.txt").exists() and git(wt, "status", "--porcelain") == "", "the dirty tree must be committed clean"
    assert git(wt, "log", "-1", "--format=%s").startswith("WIP"), "the service stop must save uncommitted work"
    assert (root / "queue" / "s-stop-cont.md").exists(), "the saved work must come back as one -cont"
    assert (root / "done" / "s-stop.md").exists() and not (root / "taken" / "s-stop.md").exists()
    assert any(c[3] == "stopped" and "cont queued" in c[4] for c in rows_for(run, "s-stop")), states(run, "s-stop")
    run.recover_taken()   # a second pass must not requeue the job again
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == ["s-stop-cont.md"], "the job must be requeued exactly once"


def test_commit_nothing_on_a_code_brief_is_never_a_plain_success(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "exit 0\n")   # the lane claims success but changes nothing
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "code-noop", repo, "Fix the off-by-one bug in parser.py and commit the fix.")
    worker_once(run, root, "laneA")

    assert (root / "done" / "code-noop.md").exists()
    assert "ok" not in states(run, "code-noop"), states(run, "code-noop")
    assert set(states(run, "code-noop")) & {"noop", "no_work"}, states(run, "code-noop")
    from swarm.core import history as sr
    last = rows_for(run, "code-noop")[-1]
    assert sr.report_outcome(last) != "ok", "a code brief with commits=0 must not be stored as ok"
    assert (root / "queue" / "code-noop-retry.md").exists(), "it must be requeued once as -retry"


def _never_writes_its_report(swarm_stack, tmp_path, fake_bin):
    """A job that commits but never writes the file its output: line promises, run until it is out of the queue."""
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo work > made.txt\ngit add -A\ngit -c user.name=t -c user.email=t@t commit -qm work\nexit 0\n")
    put_brief(root / "queue", "t-out", mkrepo(tmp_path / "repo"), "Do the work.\n", extra="output: REPORT.md\nreview: none\n")
    worker_once(run, root, "laneA")
    assert (root / "queue" / "t-out-retry.md").exists(), "missing output must give one retry"   # and a second pass without one never ends
    os.utime(root / "queue" / "t-out-retry.md", (1, 1))   # a brief under 5 s old is left for the next look, 20 s later
    return stack, root, run


def test_missing_output_retries_once_then_fails(swarm_stack, tmp_path, fake_bin):
    stack, root, run = _never_writes_its_report(swarm_stack, tmp_path, fake_bin)
    from swarm.core import history as sr
    assert sr.report_outcome(rows_for(run, "t-out")[-1]) == "requeue", states(run, "t-out")
    worker_once(run, root, "laneA")
    assert "fail missing_output" in states(run, "t-out"), states(run, "t-out")
    assert not list((root / "queue").glob("t-out*")), "the retry must not retry again"
    assert sr.report_outcome(rows_for(run, "t-out")[-1]) == "fail", states(run, "t-out")


@pytest.mark.parametrize("names,outside,want,state", [(["A"], True, "WANTED.md", "ok"), (["A"], False, "WANTED.md", "ok"), (["A"], True, "WANTED.json", "fail missing_output"),
                                                     (["A", "B"], True, "WANTED.md", "fail missing_output")])
def test_one_new_report_under_another_name_counts_as_the_output(swarm_stack, tmp_path, fake_bin, names, outside, want, state):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    make = "".join(f"echo {n} > reports/{n}.md\n" for n in names)
    fake_opencode(fake_bin, f"mkdir -p reports\n{make}git add -f reports\ngit -c user.name=t -c user.email=t@t commit -qm work\nexit 0\n")
    path = str(tmp_path / "owner" / want) if outside else f"reports/{want}"
    put_brief(root / "queue", "t-alt", mkrepo(tmp_path / "repo"), "Report only.\n", extra=f"output: {path}\nreview: none\n")
    worker_once(run, root, "laneA")
    assert state in states(run, "t-alt"), states(run, "t-alt")
    assert (root / "queue" / "t-alt-retry.md").exists() == (state != "ok")
    if outside: assert (tmp_path / "owner" / want).exists() == (state == "ok")


def test_an_output_in_the_live_checkout_is_read_in_the_worktree_and_a_private_report_never_counts(swarm_stack, tmp_path):
    run = swarm_stack(LANES).load("run")
    repo, wt = mkrepo(tmp_path / "repo"), tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "lane/x-swarm", str(wt))
    (repo / "docs").mkdir(); (repo / "docs" / "R.md").write_text("old\n")
    task = {"id": "x", "cwd": str(repo), "tree": (str(repo), str(wt), "lane/x-swarm", git(wt, "rev-parse", "HEAD").strip()), "opts": {"output": str(repo / "docs" / "R.md")}, "t_start": time.time() + 60}
    assert run.gates.output_gate(task, "ok") == "fail missing_output", "the old live file is not this job's"
    task["t_start"] = 1.0
    assert run.gates.output_gate(task, "ok") is None, "written this run at the exact path the brief names"
    (wt / "docs").mkdir(); (wt / "docs" / "R.md").write_text("new\n")
    assert run.gates.output_gate(task, "ok") is None and (repo / "docs" / "R.md").read_text() == "old\n"
    task["opts"]["output"] = str(tmp_path / "owner" / "R.json")
    (wt / "priv_reports").mkdir(); (wt / "priv_reports" / "R.json").write_text("{}"); git(wt, "add", "-f", "."); git(wt, "commit", "-qm", "private")
    assert run.gates.output_gate(task, "ok") == "fail missing_output"
    (wt / "reports").mkdir(); (wt / "reports" / "r.json").write_text("{}"); git(wt, "add", "-f", "."); git(wt, "commit", "-qm", "copy")
    assert run.gates.output_gate(task, "ok") is None and (tmp_path / "owner" / "R.json").exists()


def test_missing_output_is_not_stored_as_a_success(swarm_stack, tmp_path, fake_bin):
    stack, root, run = _never_writes_its_report(swarm_stack, tmp_path, fake_bin)
    worker_once(run, root, "laneA")
    tm = stack.load("swarm.core.telemetry")
    point_root(root, tm)
    tm.ingest(now=dt.datetime.now(dt.timezone.utc), db=str(tmp_path / "no-opencode.db"))
    with contextlib.closing(sqlite3.connect(root / "telemetry.db")) as con:
        stored = con.execute("SELECT job, ok, success FROM jobs WHERE job LIKE 't-out%'").fetchall()
    if not stored: pytest.fail("nothing was stored", pytrace=False)
    assert all(ok == 0 and success == 0 for _job, ok, success in stored), stored


def test_groom_folds_exact_duplicates_keeps_every_asker_and_never_requeues_a_drop(swarm_stack, tmp_path,
                                                                                 fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    o = stack.load("swarm.ops_loop")
    repo = mkrepo(tmp_path / "repo")
    body = "Find one real bug in the parser and fix it."
    put_brief(root / "queue", "audit-aaa-1223", repo, body)
    put_brief(root / "queue", "audit-bbb-1223", repo, body)   # exact duplicate
    put_brief(root / "queue", "hunt-ccc-1223", repo, "Hunt for bugs in the parser.")
    put_brief(root / "queue", "hunt-ccc-1223-cont", repo, "Continue hunt-ccc-1223.")

    o.groom({}, dry=False, conf={})

    kept = sorted(p.name for p in (root / "queue").glob("*.md"))
    assert kept == ["audit-aaa-1223.md", "hunt-ccc-1223-cont.md"], kept
    assert (root / "queue-merged" / "audit-bbb-1223.md").exists(), "the duplicate is kept, not deleted"
    dups = (root / "queue-merged" / "DUPS.tsv").read_text()
    assert "audit-aaa-1223\taudit-bbb-1223" in dups, dups   # every asker is named against the brief that carries it
    assert (root / "done" / "hunt-ccc-1223.md").exists(), "a brief superseded by its -cont is dropped"

    before = sorted(p.name for p in (root / "queue").glob("*.md"))
    run.recover_taken()   # a dropped brief must not be requeued by the recovery pass
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == before, "a dropped brief came back"


def test_two_briefs_with_one_text_and_different_commands_are_two_jobs(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    repo, body = mkrepo(tmp_path / "repo"), "Run the command and report what it prints."
    put_brief(root / "queue", "audit-a-1", repo, body, extra="where: sandbox\nrun: make a\n")
    put_brief(root / "queue", "audit-b-1", repo, body, extra="where: sandbox\nrun: make b\n")
    put_brief(root / "queue", "audit-c-1", repo, body, extra="where: sandbox\nrun: make b\npriority: 3\n")   # only its place in the queue differs
    stack.load("swarm.ops_loop").groom({}, dry=False, conf={})
    left = {p.stem for p in (root / "queue").glob("*.md")}
    assert "audit-a-1" in left and len(left & {"audit-b-1", "audit-c-1"}) == 1, left


def test_blocked_brief_at_the_queue_head_does_not_stop_later_briefs(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    (root / "taken" / "dep.md").write_text(f"cwd: {repo}\nlane: any\nDo dep.\n")   # dep is running: the head brief waits on it
    put_brief(root / "queue", "blocked", repo, "Do blocked.", extra="after: dep\n", age=120)
    put_brief(root / "queue", "later", repo, "Do later.", age=30)

    task = run.take("laneA")
    assert task and task["id"] == "later", task
    assert (root / "queue" / "blocked.md").exists(), "the blocked brief stays queued for its turn"


def _drive_stub(run, root, lane_name, name, state, out="x", brief="do it", opts=None):
    """One pass of run.worker() over one queued brief with a stubbed run.run()."""
    f = run.QUEUE / f"{name}.md"
    if not f.exists():
        f.write_text("x")
    text = f.read_text()
    task = {"id": name, "cwd": str(root / "repo"), "key": name,
            "brief": brief if brief is not None else (text.split("\n", 2)[-1] or "do A and B"),
            "file": run.TAKEN / f.name, "opts": opts or {}}
    f.rename(task["file"])
    run.running.append(name)
    jobs = [task]
    run.take = lambda l, sbx_only=False: jobs.pop() if jobs and not sbx_only else None
    run.claim.take = lambda l, sbx_only=False: jobs.pop() if jobs and not sbx_only else None

    def fake_run(l, t):
        (run.OUT / "x.log").write_text(out.ljust(500) if out != "banner" else out)
        (root / "STOP").touch()
        return state, "-", "x.log"

    import swarm.core.worker as _w
    _w.run = fake_run
    run.worker(lane_name)
    (root / "STOP").unlink()


def test_sigterm_requeues_oom_requeues_once_and_scope_oom_maps_rc(swarm_stack, fake_bin, monkeypatch):
    import types
    stack = swarm_stack({"free": lane(tool="opencode", model="test/free", gateway="test", cap=1)})
    root, run = boot(stack, fake_bin)
    (root / "repo").mkdir()
    run.pools.STOPPING[0] = 0
    run.SPACING = 0
    monkeypatch.setattr(run, "host_busy", lambda: False)
    monkeypatch.setattr(run._offload, "host_busy", lambda: False)
    monkeypatch.setattr(run, "plan_used", lambda lane: 0)
    monkeypatch.setattr(run._worker, "plan_used", lambda lane: 0)
    monkeypatch.setattr(run, "go_ok", lambda: True)
    monkeypatch.setattr(run.pools, "go_ok", lambda: True)
    run.pools.cap["free"], run.stepped["free"] = 1, 1e12
    run.tried.clear()

    for _ in range(5):
        _drive_stub(run, root, "free", "term", "fail rc=-15")
        assert (run.QUEUE / "term.md").exists() and not (run.DONE / "term.md").exists(), "SIGTERM must requeue the brief"
        assert "term" not in run.tried, run.tried
    assert not (root / "STUCK.md").exists(), "SIGTERM kills must not mark the brief stuck"

    _drive_stub(run, root, "free", "oom1", "fail rc=-9")
    assert (run.QUEUE / "oom1.md").exists() and not (run.DONE / "oom1.md").exists(), "first OOM requeues once"
    assert (run.QUEUE / "oom1.md").read_text().count("killed at the job memory cap") == 1, "the rerun is told what killed the last one"
    assert "oom1" not in run.tried, run.tried
    assert "\toom\t" in (root / "STATUS.tsv").read_text(), (root / "STATUS.tsv").read_text()
    _drive_stub(run, root, "free", "oom1", "fail rc=-9")
    assert not (run.QUEUE / "oom1.md").exists() and (run.DONE / "oom1.md").exists(), "second OOM fails instead of burning host attempts"
    assert "oom1" in run.tried, run.tried
    assert not (run.QUEUE / "oom1-cont.md").exists(), "a failed OOM brief leaves no continuation"

    monkeypatch.setattr(run.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="oom-kill\n", returncode=0))
    assert run.scope_oom(run.scope_name("sw-oom:scoped/job")) is True
    assert run.scope_rc(-15, run.scope_name("sw-oom:scoped/job")) == -9
    assert run.scope_name("sw-oom:scoped/job") == "swarmjob-sw-oom-scoped-job", run.scope_name("sw-oom:scoped/job")
    monkeypatch.setattr(run.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="success\n", returncode=0))
    assert run.scope_oom("sw-quiet") is False and run.scope_rc(-15, "sw-quiet") == -15
    assert run.scope_rc(124, "sw-quiet") == 124 and run.scope_rc(-15, None) == -15 and run.scope_rc(-9, "sw-quiet") == -9


def test_provider_outage_and_credit_depletion_pause_only_no_operator_row(swarm_stack, fake_bin, monkeypatch):
    stack = swarm_stack({
        "deepseek": lane(tool="opencode", model="opencode/deepseek", gateway="zen", cap=1, billing="payg"),
        "zen": lane(tool="opencode", model="opencode/zen", gateway="zen", cap=1, billing="payg"),
    })
    root, run = boot(stack, fake_bin)
    ops_loop = stack.load("swarm.ops_loop")
    monkeypatch.setattr(ops_loop, "LEDGER", root)
    (root / "TODO.md").write_text("# Operator to-do\n## Next\n")

    def set_out(out, rc=1):
        fake_bin.add("opencode", f'echo "{out}"; exit {rc}')

    for out, rc, want in (
        ("Error: Account authentication is unavailable", 1, "outage"),
        ("Error: model_unavailable", 1, "outage"),
        ("overloaded", 0, "ok"),
        ("Error: model_unavailable\nthe 500 lines above are quoted, credit balance is too low", 1, "fail rc=1"),
    ):
        set_out(out, rc)
        state, _, _ = run.run("deepseek", {"id": "tout", "cwd": str(root), "brief": "x\n", "opts": {}})
        assert state == want, (out, state)

    set_out("Error: CREDIT_DEPLETED", 1)
    state, _, _ = run.run("deepseek", {"id": "tcr", "cwd": str(root), "brief": "x\n", "opts": {}})
    assert state == "quota" and run.pools.paused["deepseek"] > time.time() + 4 * 3600 and run.pools.paused.get("zen", 0) <= time.time(), (state, run.pools.paused)
    run.run("deepseek", {"id": "tcr2", "cwd": str(root), "brief": "x\n", "opts": {}})
    todo = (root / "TODO.md").read_text()
    assert "zen credit" not in todo and "top up" not in todo, todo


def test_credit_depleted_paid_lane_pauses_only_itself_and_lets_siblings_work(swarm_stack, fake_bin, monkeypatch):
    stack = swarm_stack({
        "deepseek": lane(tool="opencode", model="opencode/deepseek", gateway="zen", cap=1, billing="payg"),
        "zen": lane(tool="opencode", model="opencode/zen", gateway="zen", cap=1, billing="payg"),
    })
    root, run = boot(stack, fake_bin)
    ops_loop = stack.load("swarm.ops_loop")
    monkeypatch.setattr(ops_loop, "LEDGER", root)
    (root / "TODO.md").write_text("# Operator to-do\n## Next\n")
    fake_bin.add("opencode", 'echo "Error: CREDIT_DEPLETED"; exit 1')
    state, _, _ = run.run("deepseek", {"id": "tcr", "cwd": str(root), "brief": "x\n", "opts": {}})
    assert state == "quota", state
    assert run.pools.paused["deepseek"] > time.time() + 4 * 3600 and run.pools.paused.get("zen", 0) <= time.time(), run.pools.paused
    fake_bin.add("opencode", "echo ok")
    state2, _, _ = run.run("zen", {"id": "tok", "cwd": str(root), "brief": "x\n", "opts": {}})
    assert state2 == "ok", state2
    todo = (root / "TODO.md").read_text()
    assert "credit" not in todo.lower() and "top up" not in todo.lower(), todo


def test_noop_expected_for_resolvers_sweeps_and_maintenance(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"free": lane(cap=3)})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)
    from swarm.core import config
    monkeypatch.setattr(config, "_block", lambda name, real=config._block: {**real(name), "noop_ok_prefixes": ["ul-", "oprepeat-", "bundle-", "prep-land", "surge-prep-land", "land-"]} if name == "site" else real(name))

    resolve = {"id": "rb-swarm-fix-statusdate-1221-2",
               "brief": "resolve conflicts of lane/x onto main, keep both intents, run tests\nOn your worktree rebase lane/x onto main, resolve every conflict and commit. Last line: REPORT: sha.",
               "opts": {}}
    build = {"id": "sw-fix-thing-1", "brief": "Fix the parser bug.\n", "opts": {}}
    assert run.noop_task(build) is True
    assert run.noop_task(resolve) is False
    assert run.noop_task({"id": "sw-fix-y-1", "brief": "Rebase lane/a onto main.\n", "opts": {}}) is False
    assert run.build_noop(resolve, "no-change", "x") is False
    assert run.build_noop(build, "no-change", "x") is True
    assert run.build_noop(build, "commits=0 sha=abc", "") is True
    assert run.build_noop(build, "commits=1 sha=abc dirty=0", "REPORT: made no changes to other files") is False
    assert run.build_noop(build, "commits=0 sha=abc", "REPORT: nothing changed") is True
    assert run.noop_task({"id": "ul-sw-desk-1a-1221", "brief": "Bring lane/a onto main.\n", "opts": {}}) is False

    for sweep in ("bundle-repo-a-12210934", "bundle-repo-b-12211034-rq", "oprepeat-20261221T063000Z",
                  "oprepeat-20261221T063000Z-rq", "res-sec-shop-app-t122103",
                  "res-slim-bench-cont-cont", "resb-x-1221", "sec-remote-r3-1221c", "sec-remote-r3-1221c-rq-cont"):
        t = {"id": sweep, "brief": "Fix the parser bug.\n", "opts": {}}
        assert run.noop_task(t) is False, sweep
        assert run.build_noop(t, "commits=0 sha=abc", "") is False, sweep

    for jid, fname, text in (
        ("bundle-repo-a-12210934", "bundle.log", "REPORT: merged=none skipped=all 7\n"),
        ("oprepeat-20261221T063000Z", "oprep.log", "REPORT: already carry the pointer\n"),
        ("res-sec-shop-app-t122103", "resse.log", "REPORT: already merged\n"),
        ("sec-remote-r3-1221c", "sec.log", "REPORT: sec-remote nothing to do\n"),
    ):
        (root / "out" / fname).write_text(text)
        assert run.build_noop({"id": jid, "brief": "Fix the parser bug.\n", "opts": {}}, "commits=0 sha=abc", fname) is False

    for line in ("REPORT: already integrated into main\n", "REPORT: already carry the pointer\n", "REPORT: already merged\n"):
        (root / "out" / "rep.log").write_text(line)
        assert run.report_noop("rep.log") is True

    for jid, brief in (
        ("bundle-swarm-12211200", "Bundle finished branches so they merge once. Skip one that conflicts or is already in HEAD."),
        ("prep-land-swarm-1221", "Prep landing: rebase the repo's open READY lane branch on main, commit, report."),
        ("surge-prep-land-swarm-1221", "Prep landing: rebase the repo's open READY lane branch on main, commit, report."),
        ("surge-lint-swarm-1221", "Lint sweep, fix what is broken, report."),
        ("rb-swarm-fix-1221-2", "On your worktree rebase lane/x onto main, resolve every conflict and commit."),
        ("res-sw-x-1", "In your worktree merge lane/x into your branch, resolve the conflicts and commit."),
    ):
        task = {"id": jid, "brief": brief, "opts": {}}
        assert run.noop_task(task) is False, jid
        assert run.build_noop(task, "no-change", "") is False, jid

    # a report-only or landing brief ends no-change as its answer; a ruling brief only once every row is ruled
    for jid, brief in (("land-film-12221648", "You own landing for this repo now; 1 finished branch waits.\n"),
                       ("asks723-check-1222", "Measure telemetry and write the report. Report only, no code change.\n")):
        assert run.build_noop({"id": jid, "brief": brief, "opts": {}}, "no-change", "") is False, jid
    run.RULINGS = root / "rulings"
    run.RULINGS.mkdir(exist_ok=True)
    residue = {"id": "residue-x-1-1223", "cwd": "/w/repo", "opts": {},
               "brief": f"Rule on 1 old branch.\nWrite {run.RULINGS}/residue-x-1-1223.tsv: branch<TAB>sha<TAB>ruling; one row per branch, all 1.\n"}
    assert run.build_noop(residue, "no-change", "") is True
    (run.RULINGS / "residue-x-1-1223.tsv").write_text("lane/1\tabc1234\tin-main\trun.py:1\talready there\n")
    assert run.build_noop(residue, "no-change", "") is False

    tm = stack.load("swarm.core.telemetry")
    point_root(root, tm)
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    stamp = now.strftime("%Y-%m-%dT%H:%MZ")
    jobs = ("bundle-swarm-12211200", "prep-land-swarm-1221", "surge-lint-swarm-1221", "sw-plain-1")
    for jid in jobs:
        (root / "done" / f"{jid}.md").write_text("cwd: /w/repo\nlane: free\nFix the parser bug.\n")
    rows = []
    for jid in jobs:
        rows += [f"{stamp}\tfree\t{jid}\tstart", f"{stamp}\tfree\t{jid}\tok\tno-change\t10s\t{jid}.free.log"]
    (root / "STATUS.tsv").write_text("\n".join(rows) + "\n")
    assert tm.ingest_failures(now, {"free": {"model": "m"}}, hours=72) == 1
    with contextlib.closing(tm.connect()) as con:
        fs = dict(con.execute("SELECT job, cause FROM failures").fetchall())
    assert fs == {"sw-plain-1": "noop"}, fs


def test_unstage_pins_keeps_files_drops_pin(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane()})
    run = stack.load("run")
    d = tmp_path / "subrepo"
    d.mkdir()
    git(d, "init", "-q")
    git(d, "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",lib/sub")
    (d / "a").write_text("1")
    git(d, "add", "a")
    git(d, "commit", "-qm", "base")
    git(d, "update-index", "--cacheinfo", "160000," + "2" * 40 + ",lib/sub")
    (d / "a").write_text("2")
    git(d, "add", "a")
    run.unstage_pins(str(d))
    assert git(d, "diff", "--cached", "--name-only").split() == ["a"]


def test_recover_taken_boxed_job_writes_restart_row(swarm_stack):
    stack = swarm_stack({"free": lane()})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)
    (root / "taken" / "boxed.md").write_text(f"cwd: {root}\nlane: any\nTask\n")
    run.note("free", "boxed", "start")
    run.BOXED["boxed"] = "box-123"
    run.recover_taken()
    rows = [r for r in run.status_rows() if r[2] == "boxed" and r[3] != "start"]
    assert len(rows) == 1 and rows[0][1:6] == ["free", "boxed", "stopped", "requeued", "saved: none box=box-123"], rows
    assert (root / "queue" / "boxed.md").exists() and run.restart_stopped("boxed")


def test_recover_taken_saves_dirty_worktree_as_cont_and_requeues_untouched(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"deepseek": lane()})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "worktree", "add", "-q", "-b", "lane/a1-swarm", str(root / "work" / "a1"))
    (root / "work" / "a1" / "f.txt").write_text("half done")
    for i in ("a1", "b2"):
        (root / "taken" / f"{i}.md").write_text(f"cwd: {repo}\nlane: deepseek\nbuild {i}\n")
    monkeypatch.setattr(run, "git", lambda cwd, *a: git(cwd, *a, check=False).strip())
    monkeypatch.setattr(run._worker, "git", lambda cwd, *a: git(cwd, *a, check=False).strip())
    run.recover_taken()
    assert not list((root / "taken").glob("*.md")), "taken not emptied"
    assert (root / "queue" / "a1-cont.md").exists() and "lane/a1-swarm" in (root / "queue" / "a1-cont.md").read_text()
    assert (root / "done" / "a1.md").exists(), "a1 original should be parked in done once its cont exists"
    assert (root / "queue" / "b2.md").exists(), "b2 should return to queue unchanged"
    assert git(root / "work" / "a1", "log", "-1", "--format=%s").strip().startswith("WIP"), "work not committed"
    src = pathlib.Path(run.__file__).read_text()
    exec_src = pathlib.Path(run.__file__).with_name("execute.py").read_text()
    assert "signal.signal(signal.SIGTERM, on_term)" in src and "save_wip(lane, task, tree" in exec_src


def test_saved_work_continuation_records_who_asked(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"deepseek": lane()})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "worktree", "add", "-q", "-b", "lane/a2-swarm", str(root / "work" / "a2"))
    (root / "work" / "a2" / "f.txt").write_text("half done")
    (root / "taken" / "a2.md").write_text(f"cwd: {repo}\nlane: deepseek\nby: run:alice\nbuild a2\n")
    monkeypatch.setattr(run, "git", lambda cwd, *a: git(cwd, *a, check=False).strip())
    monkeypatch.setattr(run._worker, "git", lambda cwd, *a: git(cwd, *a, check=False).strip())
    run.recover_taken()
    text = (root / "queue" / "a2-cont.md").read_text()
    assert "\nby: run:alice\n" in text, text
    assert (root / "done" / "a2.md").exists()
    assert run.spawn_by_line({"id": "a2", "file": str(root / "done" / "a2.md"), "brief": "build a2"}) == "by: run:alice\n"


def test_split_on_fail_is_dropped(swarm_stack, fake_bin, monkeypatch):
    stack = swarm_stack({k: lane() for k in ("free", "devin", "grok", "subq", "spare")})
    root, run = boot(stack, fake_bin)
    (root / "repo").mkdir()
    run.pools.STOPPING[0] = 0
    run.SPACING = 0
    monkeypatch.setattr(run, "host_busy", lambda: False)
    monkeypatch.setattr(run._offload, "host_busy", lambda: False)
    monkeypatch.setattr(run, "plan_used", lambda lane: 0)
    monkeypatch.setattr(run._worker, "plan_used", lambda lane: 0)
    monkeypatch.setattr(run, "go_ok", lambda: True)
    monkeypatch.setattr(run.pools, "go_ok", lambda: True)
    run.pools.cap["free"], run.stepped["free"] = 1, 1e12
    run.tried.clear()

    _drive_stub(run, root, "free", "big", "fail rc=1", "\x1b[31mboom-tail\x1b[0m", brief=None)
    assert (run.QUEUE / "big.md").exists() and not (run.QUEUE / "split-big.md").exists(), "first failure retries"
    run.tried["big"] = {"devin"}
    _drive_stub(run, root, "free", "big", "fail rc=1", "\x1b[31mboom-tail\x1b[0m", brief=None)
    assert not (run.QUEUE / "split-big.md").exists(), "a twice-failed brief is no longer split"
    assert (run.QUEUE / "big.md").exists(), "and it retries as is until its lanes run out"
    run.tried["big"] = {"devin", "grok", "subq"}
    _drive_stub(run, root, "free", "big", "fail rc=1", "\x1b[31mboom-tail\x1b[0m", brief=None)
    assert not (run.QUEUE / "split-big.md").exists(), "no split at any attempt"
    assert not (run.QUEUE / "big.md").exists() and "`big`" in (root / "STUCK.md").read_text(), (root / "STUCK.md").read_text()


def test_a_failed_dependency_parks_the_brief_instead_of_waiting_forever(swarm_stack, tmp_path, fake_bin):
    root, run = boot(swarm_stack(LANES), fake_bin)
    repo = mkrepo(tmp_path / "repo")
    run.AFTER_GRACE_S = 0
    (root / "STATUS.tsv").write_text("00:00Z\tlaneA\tbad\tfail rc=1\t-\n")
    put_brief(root / "queue", "third", repo, "Do third.", extra="after: bad\n")
    assert run.take("laneA") is None
    assert (root / "queue-parked" / "third.md").exists()


def test_no_review_is_queued_for_a_failed_or_whitespace_only_build(swarm_stack, tmp_path, fake_bin):
    """A review costs a model run: only a successful build with a substantive diff gets one."""
    root, run = boot(swarm_stack(LANES), fake_bin)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()

    def reviewed(tid, state, text):
        wt = root / "work" / tid
        git(repo, "worktree", "add", "-q", "-b", f"lane/{tid}-swarm", str(wt))
        (wt / "a.txt").write_text(text)
        git(wt, "commit", "-qam", tid)
        run.receipt({"id": tid, "opts": {}}, (str(repo), str(wt), f"lane/{tid}-swarm", base), "laneA", state)
        return (root / "queue" / f"rv-{tid}.md").exists()

    assert not reviewed("failed", "fail rc=1", "work\n")
    assert not reviewed("blank", "ok", "base \n\n")
    assert reviewed("good", "ok", "substantive\n")


def test_a_landhost_job_that_commits_real_code_gets_a_review(swarm_stack, tmp_path, fake_bin):
    root, run = boot(swarm_stack(LANES), fake_bin)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()

    def reviewed(tid, review="none"):
        wt = root / "work" / tid
        git(repo, "worktree", "add", "-q", "-b", f"lane/{tid}-swarm", str(wt))
        (wt / "a.txt").write_text(f"work {tid}\n")
        git(wt, "commit", "-qam", tid)
        run.receipt({"id": tid, "opts": {"review": review}}, (str(repo), str(wt), f"lane/{tid}-swarm", base), "laneA", "ok")
        return (root / "queue" / f"rv-{tid}.md").exists()

    assert reviewed("landhost-repo-12312300"), "a landhost job that changed real code is reviewed despite review: none"
    assert not reviewed("plain-job"), "another review: none build is still not reviewed"
    assert not reviewed("owner-job", "owner"), "a review: owner build is still left to its owner"


def test_a_review_with_an_empty_range_is_skipped_not_run(swarm_stack, tmp_path, fake_bin):
    root, run = boot(swarm_stack(LANES), fake_bin)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "--short", "HEAD").strip()
    put_brief(root / "queue", "rv-empty", repo, f"Independent review of commits {base}..HEAD in this repo.")
    assert run.take("laneA") is None
    assert (root / "done" / "rv-empty.md").exists() and states(run, "rv-empty") == ["skipped"]


def test_a_repeat_timeout_doubles_the_continuation_timeout(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"free": lane(time_limit_s=60)})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)
    monkeypatch.setattr(run, "_post_stuck", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(run._execute, "_post_stuck", lambda *a, **k: None, raising=False)
    repo = mkrepo(tmp_path / "repo")
    wt = root / "work" / "t-124"
    git(repo, "worktree", "add", "-q", "-b", "lane/t-124-swarm", str(wt))
    (wt / "wip.txt").write_text("partial\n")
    base = git(repo, "rev-parse", "HEAD").strip()
    (root / "STATUS.tsv").write_text("00:00Z\tfree\tt-124\tfail rc=124\tx\t-\t-\n")
    task = {"id": "t-124-cont", "cwd": str(repo), "brief": "Continue t-124.", "opts": {}, "file": root / "taken" / "t-124-cont.md"}
    run.save_wip("free", task, (str(repo), str(wt), "lane/t-124-swarm", base), "timed out, continue", rc=124)
    cont = root / "queue" / "t-124-cont-cont.md"
    assert cont.exists() and "timeout: 120" in cont.read_text()


def test_a_cont_brief_maps_its_worktree_output_back_to_the_repo(swarm_stack, tmp_path, fake_bin, monkeypatch):
    from swarm.core import brief
    stack = swarm_stack({"free": lane(time_limit_s=60)})
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    wt = root / "work" / "t-125"
    git(repo, "worktree", "add", "-q", "-b", "lane/t-125-swarm", str(wt))
    (wt / "wip.txt").write_text("partial\n")
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(run, "_post_stuck", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(run._execute, "_post_stuck", lambda *a, **k: None, raising=False)
    task = {"id": "t-125-cont", "cwd": str(repo), "brief": "Continue t-125.", "opts": {"output": str(wt / "unlanded.md")}, "file": root / "taken" / "t-125-cont.md"}
    run.save_wip("free", task, (str(repo), str(wt), "lane/t-125-swarm", base), "timed out, continue", rc=124)
    text = (root / "queue" / "t-125-cont-cont.md").read_text()
    assert f"output: {repo}/unlanded.md\n" in text and str(wt) not in text
    new_wt = root / "work" / "t-125-cont-cont"; new_wt.mkdir()
    (new_wt / "unlanded.md").write_text("report\n")
    next_task = {"id": "t-125-cont-cont", "cwd": str(repo), "tree": (str(repo), str(new_wt), "lane/t-125-cont-cont-swarm", base),
                 "opts": brief.options(brief.parse_headers(text)[0]), "t_start": time.time() - 60}
    assert run.gates.output_gate(next_task, "ok") is None


def test_a_job_worktree_is_never_clobbered_and_held_is_never_a_base(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES, repos={"parallel": True})
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    main = git(repo, "rev-parse", "HEAD").strip()

    def work(cwd, name):
        (pathlib.Path(cwd) / name).write_text("x\n")
        git(cwd, "add", "-A")
        git(cwd, "commit", "-qm", name)
        return git(cwd, "rev-parse", "HEAD").strip()

    own = tmp_path / "own"
    git(repo, "worktree", "add", "-q", "-b", "held/feature", str(own))
    work(own, "parked")
    cwd, _ = run.worktree({"id": "b1", "cwd": str(own), "brief": "b", "opts": {}})
    assert git(cwd, "rev-parse", "HEAD").strip() == main

    task = {"id": "b3", "cwd": str(repo), "brief": "b", "opts": {}}
    cwd, _ = run.worktree(task)
    git(cwd, "checkout", "-q", "-b", "side")
    (pathlib.Path(cwd) / "a.txt").write_text("dirty\n")
    with pytest.raises(RuntimeError, match="is on "):
        run.worktree(task)
    assert (pathlib.Path(cwd) / "a.txt").read_text() == "dirty\n"
    git(cwd, "checkout", "-q", "--", "a.txt")
    git(cwd, "checkout", "-q", "--detach")
    loose = work(cwd, "loose")
    run.worktree(task)
    assert loose in git(repo, "for-each-ref", "--format=%(objectname)", "refs/swarm-left"), "commits on no branch stay reachable"


def test_a_stale_job_is_requeued_once_then_reported_stuck(swarm_stack, fake_bin, monkeypatch):
    stack = swarm_stack(LANES)
    root, _ = boot(stack, fake_bin)
    from swarm import ops_loop as o
    point_root(root, o)
    stamp = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%MZ")
    for tid in ("st1", "st2-rq"):
        (root / "done" / f"{tid}.md").write_text(f"cwd: {root}\nlane: any\nFix the parser bug.\n")
    rows = [[stamp, "laneA", "st1", "start"], [stamp, "laneA", "st2-rq", "start"]]
    added, posts = [], []

    def add(bid, text):
        added.append(bid)
        (root / "queue" / f"{bid}.md").write_text(text)
        return True

    monkeypatch.setattr(o, "DRY", False)
    monkeypatch.setattr(o.sw, "status_rows", lambda *a: iter(rows))
    monkeypatch.setattr(o, "add_brief", add)
    monkeypatch.setattr(o, "post", lambda st, to, text, key=None: posts.append(key) or True)
    o.requeue({})
    o.requeue({})
    assert added == ["st1-rq"]
    assert "`st2-rq`" in (root / "STUCK.md").read_text() and len(posts) == 1, posts


def test_a_stalled_review_is_requeued_once_then_reported_stuck(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    root = stack.root
    from swarm import ops_loop as o
    point_root(root, o)
    stamp = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%MZ")
    for tid in ("rv-st", "rv-two-rq"):
        (root / "done" / f"{tid}.md").write_text(f"cwd: {tmp_path}\nlane: any\nIndependent review of commits main..HEAD.\n")
    rows = [[stamp, "laneA", "rv-st", "start"], [stamp, "laneA", "rv-two-rq", "start"]]
    added, posts = [], []
    def add(bid, text):
        added.append(bid)
        (root / "queue" / f"{bid}.md").write_text(text)
        return True
    monkeypatch.setattr(o, "DRY", False)
    monkeypatch.setattr(o, "brief_work_exists", lambda *a: True)
    monkeypatch.setattr(o.sw, "status_rows", lambda *a: iter(rows))
    monkeypatch.setattr(o, "add_brief", add)
    monkeypatch.setattr(o, "post", lambda st, to, text, key=None: posts.append(key) or True)
    o.requeue({})
    o.requeue({})
    assert added == ["rv-st-rq"]
    assert "`rv-two-rq`" in (root / "STUCK.md").read_text() and len(posts) == 1, posts


def test_a_stalled_review_is_not_requeued_while_its_original_is_taken(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack(LANES)
    root, run, o = stack.root, stack.load("run"), stack.load("swarm.ops_loop")
    point_root(root, run); point_root(root, o)
    stamp = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%MZ")
    body = f"cwd: {tmp_path}\nlane: any\nIndependent review of commits main..HEAD.\n"
    (root / "done" / "rv-open.md").write_text(body)
    (root / "taken" / "rv-open.md").write_text(body)
    (root / "STATUS.tsv").write_text(f"{stamp}\tlaneA\trv-open\tstart\t{stamp}\n")
    rows = [[stamp, "laneA", "rv-open", "start"]]
    added = []
    def add(bid, text):
        if not run.queue_brief(root / "queue" / f"{bid}.md", text): return False
        added.append(bid); return True
    monkeypatch.setattr(o, "DRY", False)
    monkeypatch.setattr(o, "brief_work_exists", lambda *a: True)
    monkeypatch.setattr(o.sw, "status_rows", lambda *a: iter(rows))
    monkeypatch.setattr(o, "add_brief", add)
    monkeypatch.setattr(o, "post", lambda st, to, text, key=None: True)
    o.requeue({})
    assert added == [], "a review retry is not queued while the original review is still taken"


def test_provider_errors_requeue_a_brief_at_most_twice(swarm_stack, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    (root / "out" / "e.log").write_text("Error: Upstream request failed\n")
    retry = lambda tid: run.provider_retry(tid, "fail rc=1", "opencode", "e.log")
    assert [retry("p"), retry("p-rq"), retry("p-rq-rq")] == [True, True, False], "a dead provider must not loop one brief"
    (root / "out" / "e.log").write_text("AssertionError: the fix is wrong\n")
    assert retry("q") is False, "the job's own failure is not the provider's"


def test_gateway_403_and_timed_out_errors_requeue_the_brief(swarm_stack, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    def retry(tid, text):
        (root / "out" / "e.log").write_text(text)
        return run.provider_retry(tid, "fail rc=1", "opencode", "e.log")
    assert retry("g1", "Error: HTTP 403 Forbidden\n") is True, "a provider 403 must retry off the lane, not burn the attempt"
    assert retry("g2", "Provider response headers timed out after 300000ms\n") is True, "a provider timeout must retry off the lane, not burn the attempt"
    assert retry("g3", "Error: HTTP 504 gateway timeout\n") is True


def test_service_stop_saves_the_other_jobs_when_one_save_fails(swarm_stack, tmp_path, fake_bin, monkeypatch):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    proc = subprocess.Popen(["sleep", "60"])
    for tid in ("bad", "good"):
        wt = root / "work" / tid
        git(repo, "worktree", "add", "-q", "-b", f"lane/{tid}-swarm", str(wt))
        (wt / "wip.txt").write_text("partial work\n")
        taken = root / "taken" / f"{tid}.md"
        taken.write_text(f"cwd: {repo}\nlane: any\nFix the bug.\n")
        run.live.append((proc, "laneA", {"id": tid, "cwd": str(repo), "brief": "Fix the bug.", "file": taken, "t_start": time.time() - 120},
                         (str(repo), str(wt), f"lane/{tid}-swarm", base)))
    real = run.save_wip

    def flaky(lane_, task, tree, why, rc=None):
        if task["id"] == "bad": raise RuntimeError("boom")
        return real(lane_, task, tree, why, rc)

    monkeypatch.setattr(run, "save_wip", flaky)
    monkeypatch.setattr(run._execute, "save_wip", flaky)
    monkeypatch.setattr(run.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))
    try:
        with pytest.raises(SystemExit):
            run._execute.stop_all()
    finally:
        proc.kill(); proc.wait()
    assert (root / "queue" / "good-cont.md").exists(), "one broken save must not abandon the next job's work"
    assert (root / "queue" / "bad.md").exists(), "the job whose save failed goes back to the queue"


def test_a_stop_signal_returns_at_once_and_one_stuck_save_does_not_cost_the_other_jobs(swarm_stack, tmp_path, fake_bin, monkeypatch):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    stuck, saved = threading.Event(), []
    for tid in ("a-stuck", "good1", "good2"):
        (root / "taken" / f"{tid}.md").write_text(f"cwd: {tmp_path}\nlane: any\nFix the bug.\n")
        run.live.append((types.SimpleNamespace(wait=lambda timeout: 0), "laneA", {"id": tid}, None))
    monkeypatch.setattr(run, "kill_job", lambda *a: None)
    monkeypatch.setattr(run._execute, "stop_job", lambda lane_, task, tree: stuck.wait(20) if task["id"] == "a-stuck" else saved.append(task["id"]))
    monkeypatch.setattr(run.os, "_exit", lambda code: None)
    try:
        run.on_term(15, None)
        assert run.pools.STOPPING[0] and not saved, "the handler only asks for the stop"
        run._execute.stop_all(budget=0.5)
        assert sorted(saved) == ["good1", "good2"]
        assert (root / "taken" / "a-stuck.md").exists(), "a save that is still running is left to the next start"
    finally:
        stuck.set(); run.pools.STOPPING[0] = False; run.live.clear()


def test_core_tick_runs_with_every_operator_addon_off(swarm_stack, tmp_path, fake_bin):
    """One core pass (take a brief, run it on a lane, file it) calls nothing in swarm/addons.

    The add-ons are still imported by flat wiring (batch_rb, media_jobs); what must hold is that none of their code runs.
    """
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo ok\n")
    put_brief(root / "queue", "t-core", mkrepo(tmp_path / "repo"), "Say what a.txt holds.")
    addons = str(pathlib.Path(__file__).resolve().parents[1] / "src" / "swarm" / "addons")
    called = []

    def spy(frame, event, arg):
        if event == "call" and frame.f_code.co_filename.startswith(addons) and frame.f_code.co_name != "<module>":
            called.append(f"{pathlib.Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}")

    before = sys.getprofile()
    threading.setprofile(spy)
    sys.setprofile(spy)
    try:
        worker_once(run, root, "laneA")
    finally:
        sys.setprofile(before)
        threading.setprofile(None)
    assert (root / "done" / "t-core.md").exists(), states(run, "t-core")
    assert called == []


def test_the_tick_queues_no_filler_probe_brief(tmp_path, monkeypatch):
    """Operator 21 Dec: real work only. The filler-probe enqueue is deleted and a tick on an empty stack queues nothing."""
    import argparse
    import inspect
    from swarm.addons import feed
    import swarm.cli as cli
    assert not hasattr(feed, "enqueue_probes") and not hasattr(feed, "PROBE_TASK"), "the filler-probe path must stay deleted"
    assert "enqueue_probes" not in inspect.getsource(cli.cmd_tick)
    assert "enqueue_probes" not in inspect.getsource(cli._cmd_tick)
    for d in ("queue", "taken", "done", "queue-parked", "live", "out"):
        (tmp_path / d).mkdir()
    sw = cli
    for name, value in {"ROOT": tmp_path, "load": lambda: {"tick": {}, "lanes": {}}, "cmd_land": lambda a: None, "cmd_nudge": lambda a: None, "cmd_status": lambda a: None}.items():
        monkeypatch.setattr(sw, name, value)
    monkeypatch.setattr(sw.mirror, "tick_sync", lambda *a, **k: None)
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: None)
    sw.cmd_tick(argparse.Namespace(json=False))
    assert list((tmp_path / "queue").iterdir()) == []


def test_a_balance_402_holds_the_lane_or_gateway_even_with_a_live_probe_marker(swarm_stack, fake_bin, monkeypatch):
    stack = swarm_stack({
        "deepseek": lane(tool="opencode", model="opencode/deepseek", gateway="zen", cap=1, billing="payg"),
        "free": lane(tool="opencode", model="opencode/free", gateway="free", cap=1, cost="free"),
    })
    root, run = boot(stack, fake_bin)
    healthy_host(monkeypatch, run, stack.load("swarm.boxes.offload"))
    fake_bin.add("opencode", 'echo "Error: HTTP 402 billed from your balance; Your balance is empty"; exit 1')
    for ln in ("deepseek", "free"):
        run.HOST.clear()
        (root / "live" / ln).write_text("")   # a live doctor/probe marker must not lift a balance hold
        state, _, _ = run.run(ln, {"id": f"t402-{ln}", "cwd": str(root), "brief": "x\n", "opts": {}})
        assert state == "quota", (ln, state)
        assert run.pools.hold_active(ln, time.time()), (ln, run.pools.paused, run.pools.hold_causes)
        assert not (root / "live" / ln).exists(), "credit hold clears the live marker"
    assert run.pools.paused["deepseek"] > time.time() + 4 * 3600
    assert run.pools.paused["free"] > time.time() + 4 * 3600, "a free lane holds its gateway"
    assert run.pools.hold_causes.get("deepseek") == "balance-lane" and run.pools.hold_causes.get("free") == "credit"
    saved = __import__("json").loads((root / "pauses.json").read_text())
    assert saved["holds"].get("deepseek", 0) > time.time() + 4 * 3600
    assert saved["holds"].get("free", 0) > time.time() + 4 * 3600


def test_a_zen_free_limit_stream_error_holds_the_lane_until_the_utc_reset(swarm_stack, fake_bin, monkeypatch, tmp_path):
    """Real OpenCode Zen text (12-28 free-lane run): a free-tier usage limit is a daily allowance."""
    real = ('timestamp=2026-12-28T05:44:16.209Z level=ERROR run=e633e69b message="stream error" providerID=opencode '
            'modelID=deepseek-v4.1-flash-free session.id=ses_d44d27c94ffeB9Erf45CunQlwJ small=false agent=build mode=primary '
            'error.error="AI_APICallError: Free usage limit reached. This workspace has OpenCode Go: switch to an OpenCode Go model '
            'to keep going (in OpenCode, /connect → OpenCode Go, then /models). Details: https://opencode.ai/console/org_x/go"')
    stack = swarm_stack({"free": lane(tool="opencode", model="opencode/deepseek-v4.1-flash-free", gateway="zen-free", cap=1, cost="free")})
    root, run = boot(stack, fake_bin)
    healthy_host(monkeypatch, run, stack.load("swarm.boxes.offload"))
    repo = mkrepo(tmp_path / "repo")
    fake_opencode(fake_bin, f"cat <<'EOF'\n{real}\nEOF\nexit 1\n")
    put_brief(root / "queue", "t402-zen", repo, "Report the result.\n")
    worker_once(run, root, "free")
    assert "quota" in states(run, "t402-zen"), rows_for(run, "t402-zen")
    (root / "live" / "free").write_text("")
    assert run.pools.hold_active("free", time.time()), (run.pools.paused, run.pools.hold_causes)
    reset = (time.time() // 86400 + 1) * 86400
    assert run.pools.hold_causes.get("free") == "free-limit", run.pools.hold_causes
    assert reset <= run.pools.paused["free"] <= reset + 120, run.pools.paused
    assert not run.pools.paused.get("zen-free"), "the gateway other lanes share is not held"
    assert not run.pools.balance_held("free"), "not labelled credit"


def test_stale_retry_skips_failures_but_allows_restart_kills(swarm_stack, monkeypatch):
    stack = swarm_stack({**LANES, "laneC": lane(tool="opencode", model="test/c", gateway="test", cap=1, privacy="any")})
    root = stack.root
    from swarm import ops_loop as o
    point_root(root, o)
    stamp = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%MZ")
    (root / "done" / "fix-cont.md").write_text(f"cwd: {root}\nlane: any\nFix the parser bug.\n")
    rows = [[stamp, "laneB", "fix", "fail rc=1"], [stamp, "laneC", "fix-retry", "fail rc=-15"],
            [stamp, "laneA", "fix-cont", "start"]]
    added = {}
    monkeypatch.setattr(o.sw, "status_rows", lambda *a: iter(rows))
    monkeypatch.setattr(o, "add_brief", lambda bid, text: added.setdefault(bid, text))
    o.requeue({})
    assert "lane: laneC" in added["fix-cont-rq"].splitlines()


def test_restart_invariant_checks_the_promised_requeue(tmp_path):
    from types import SimpleNamespace
    from swarm.core.state import invariants

    rows = [["00:00Z", "a", job, "stopped", why] for job, why in
            [("lost", "requeued"), ("saved", "requeued"), ("wip", "cont queued"), ("cancel", "cancelled: operator")]]
    rows.append(["00:00Z", "a", "retried", "fail rc=-15"])
    for name in ("saved", "retried", "wip"):
        (tmp_path / "done").mkdir(exist_ok=True)
        (tmp_path / "done" / f"{name}.md").touch()
    env = SimpleNamespace(ROOT=tmp_path, sw=SimpleNamespace(status_rows=lambda hours: rows))
    assert invariants(env=env)["dropped-restart"].endswith("2 > 0: lost, wip")


def test_retry_note_preserves_author_and_gate(swarm_stack, tmp_path):
    run = swarm_stack(LANES).load("run")
    f = tmp_path / "brief.md"
    original = ("Previous attempt failed on Monday because the cache was cold.\n"
                "Previous attempt on laneA failed (test). Try a different approach and fix this before ending. Keep this example.\n"
                "Previous attempt ended ok but check_failed; satisfy it before ok.\n")
    f.write_text(original)
    for lane_name in LANES:
        run.revise_failed({"file": f}, lane_name, "fail rc=1", "Error: bad input")
    assert f.read_text().startswith(original)
    assert f.read_text()[len(original):].count("Try a different approach") == 1
    assert not run.gate_requeue({"file": f}, "fail check_failed")


def test_retry_note_redacts_before_writing(swarm_stack, tmp_path):
    run = swarm_stack(LANES).load("run")
    f = tmp_path / "brief.md"
    f.write_text("Fix foo.py.\n")
    token = "sk-" + "7" * 36
    run.revise_failed({"file": f}, "laneA", "fail rc=1", "Error: " + token)
    assert token not in f.read_text()
    assert not run.routing.privacy_scan(f.read_text())


@pytest.mark.parametrize("detail", ["Error: where: host", "Error: telegram", "Error: run the full test suite", "Error: missing on this host"])
def test_retry_note_does_not_change_routing(swarm_stack, tmp_path, detail):
    run = swarm_stack(LANES).load("run")
    from swarm.boxes.offload import brief_heavy
    f = tmp_path / "brief.md"
    f.write_text("Fix foo.py and commit.\n")
    task = {"id": "repair", "file": f, "cwd": str(tmp_path)}
    def route():
        task["brief"] = f.read_text()
        return (run.host_file_brief(task), run.brief_private(task["brief"]), brief_heavy(task),
                run.host_need(task["id"], task["cwd"], task["brief"], {}))
    before = route()
    run.revise_failed(task, "laneA", "fail rc=1", detail)
    assert route() == before


def test_retry_note_keeps_exception_tail(swarm_stack, tmp_path):
    run = swarm_stack(LANES).load("run")
    f = tmp_path / "brief.md"
    f.write_text("Fix foo.py.\n")
    trace = "Traceback (most recent call last):\n" + "    frame\n" * 100 + "ValueError: bad input"
    run.revise_failed({"file": f}, "laneA", "fail rc=1", trace)
    assert "ValueError: bad input" in f.read_text()


def test_retry_error_ignores_success_output(swarm_stack):
    stack = swarm_stack(LANES)
    stack.load("run")
    worker = stack.load("swarm.core.worker")
    assert worker._retry_error("8 passed in 19.49s", "laneA", None) == ""
    error = "boom: parser.py line 3"
    assert worker._retry_error(error, "laneA", None) == error
