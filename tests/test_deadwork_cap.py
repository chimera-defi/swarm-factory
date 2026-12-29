"""The OpenCode token cap stops at a step boundary without restarting work."""
import json
import sys
import time

import pytest

from conftest import git, lane, mkrepo, point_root


def event():
    tokens = dict(input=3, output=2, reasoning=1, cache=dict(read=7, write=2))
    return json.dumps(dict(type="step_finish", sessionID="s", part=dict(tokens=tokens))) + "\n"


def test_cap_arm_and_json_argv(swarm_stack, monkeypatch):
    stack = swarm_stack({"plain": lane()})
    from swarm.app import runner
    run = runner()
    from swarm.core import worker, prompt, tools
    point_root(stack.root, run, worker)
    monkeypatch.setattr(tools.of("opencode"), "checkout", False)
    arms = {}
    for i in range(12):
        tid = f"build-{i}"
        assert worker._token_cap(tid) == 0, "no cap unless one is configured"
        monkeypatch.setitem(run.pools.R, "tuning", {"job_token_cap": 900})
        assert worker._token_cap(tid) == 900
        monkeypatch.setitem(run.pools.R, "tuning", {"job_token_cap": 900, "token_cap_arm": True})
        on = prompt.trial_arm(tid, "token-cap")
        arms[on] = tid
        assert worker._token_cap(tid + "-retry-cont-rq") == (900 if on else 0)
        monkeypatch.setitem(run.pools.R, "tuning", {})
    monkeypatch.setitem(run.pools.R, "tuning", {"job_token_cap": 900, "token_cap_arm": True})
    assert set(arms) == {True, False}
    for on, tid in arms.items():
        spec, err = worker._command("plain", {"id": tid, "opts": {}}, str(stack.root), "brief", 10)
        assert not err and ("--format" in spec["cmd"]) == on
    assert worker._token_cap("rv2-" + arms[True]) == 0
    monkeypatch.setitem(run.pools.R, "tuning", {"job_token_cap": 0})
    assert worker._token_cap(arms[True]) == 0


def test_partial_event_counted_once(tmp_path):
    from swarm.core import worker
    log = tmp_path / "events"
    log.write_text(event() + event()[:27])
    offset, count = worker._step_tokens(log, 0)
    assert count == 15
    with log.open("a") as out:
        out.write(event()[27:])
    offset, count = worker._step_tokens(log, offset)
    assert count == 15 and worker._step_tokens(log, offset) == (offset, 0)


@pytest.mark.parametrize("private", [False, True])
def test_running_cap_preserves_wip_and_parks(swarm_stack, tmp_path, monkeypatch, private):
    stack = swarm_stack({"plain": lane()})
    from swarm.app import runner
    run = runner()
    from swarm.core import worker, execute
    root = stack.root
    point_root(root, run, worker, execute)
    monkeypatch.setattr(run, "POLL", .05)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-qb", "lane/j-swarm")
    tree = (repo, repo, "lane/j-swarm", git(repo, "rev-parse", "HEAD").strip())
    file = root / "taken/j.md"
    file.write_text("partial work")
    task = dict(id="j", token_cap=30, cwd=str(repo), file=file, tree=tree, brief="build", opts={})
    if private:
        (repo / "priv_reports").mkdir()
        (repo / "priv_reports/test.md").write_text("private")
    script = ("import signal; signal.alarm(5); open('partial','w').write('work'); "
              f"print({event()!r} * 2, flush=True); signal.pause()")
    log = root / "out/j.plain.log"
    spec = dict(env={}, model="test/model", variant=None, tool="opencode", L=lane(),
                cmd=[sys.executable, "-c", script], unit=None, mem=None, tier_plans=[], base_env={}, log=log)
    start = time.time()
    res, early = worker._run_attempt("plain", task, tree, repo, "build", spec, 10)
    state = "fail token_cap"   # a private report is saved and dropped (drop_report), so the cap is the only failure
    assert res is None and early == (state, "30 >= 30 tokens", log.name)
    assert git(repo, "show", "HEAD:partial") == "work"
    if private:
        assert "priv_reports" not in git(repo, "log", "--format=", "--name-only", f"{tree[3]}..HEAD")
        assert not (repo / "priv_reports/test.md").exists()
    worker._finish("plain", task, *early, start, slot_release=False)
    assert (root / "queue-parked/j.md").exists()
    assert not list((root / "queue").iterdir())
    assert f"{state}\t30 >= 30 tokens" in (root / "STATUS.tsv").read_text()
