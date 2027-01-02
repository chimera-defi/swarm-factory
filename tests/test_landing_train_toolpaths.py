"""A repo's check sees the per-user tool dirs (forge, bun), and a failure cached before that is run once more."""
import json
import subprocess
import time

from fixtures_land import land_cfg, train_state
from test_landing_train import _branch, _train
from swarm.core.landing import testrun


def test_host_test_run_sees_a_tool_dir_the_service_path_lacks(tmp_path, monkeypatch, configure):
    configure({"site.usual_places": ["tool binaries in ~/.tool/bin"]})
    bin_dir = tmp_path / ".tool" / "bin"
    bin_dir.mkdir(parents=True)
    tool = bin_dir / "mytool"
    tool.write_text("#!/bin/sh\necho ok\n")
    tool.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert testrun._run_tests_host("mytool", tmp_path) == (True, "ok")


def test_odd_usual_places_entries_leave_the_tool_dirs_alone(configure):
    configure({"site.usual_places": ["", None, 5, "no path here"]})
    assert testrun._tool_dirs() == []
    configure({"site.usual_places": "no path here"})   # written as one string, not a list
    assert testrun._tool_dirs() == []


def test_a_quoted_command_naming_a_missing_tool_is_not_a_gap():
    note = 'FAIL `command -v forge || echo "forge: command not found"`: 1 failed'
    assert not testrun._box_gap(note)
    assert testrun._box_gap("FAIL `pytest`: No module named foo")
    assert testrun._box_gap('FAIL `pytest`: AssertionError: `No module named foo` in output')


def test_a_test_failed_row_cached_before_the_tool_path_retries_once(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path)
    tools = tmp_path / "tools"
    tools.mkdir()
    monkeypatch.setattr(testrun, "_TOOL_DIRS", (str(tools),))
    _branch(root, repo, "tt", [("t.txt", "t\n")])
    calls = []
    monkeypatch.setattr(M, "_run_tests", lambda cmd, wt, cap=None: (calls.append(cmd), (False, "FAIL one (host)"))[1])
    now = time.time()
    M.run_tick(root=root, cfg=land_cfg(repo, tests="false"), now=now)
    row = train_state(root, "lane/tt-swarm")
    assert row["state"] == "test-failed" and row.get("envkey") == testrun._tool_env_key()

    path = root / "train.json"
    st = json.loads(path.read_text())
    st["branches"]["lane/tt-swarm"].pop("envkey")   # as a row cached before the tool dirs were on PATH
    path.write_text(json.dumps(st))

    tested = len(calls)
    M.run_tick(root=root, cfg=land_cfg(repo, tests="false"), now=now + 1)
    assert len(calls) == tested + 1, "a failure from the old PATH was not run again"
    M.run_tick(root=root, cfg=land_cfg(repo, tests="false"), now=now + 2)
    assert len(calls) == tested + 1, "the retried failure was not cached again"


def test_a_host_test_wait_is_bounded_by_the_budget_cap_and_never_above_the_setting(tmp_path, monkeypatch, configure):
    configure({"landing.test_timeout_s": 1500})
    seen = []
    def fake_run(argv, **kw):
        seen.append(kw["timeout"]); raise subprocess.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr(testrun.subprocess, "run", fake_run)
    assert testrun._run_tests_host("mytool", tmp_path, 120) == (None, "timeout 120 s"), "a cap-cut timeout is no answer, deferred not cached as test-failed"
    assert testrun._run_tests_host("mytool", tmp_path) == (False, "timeout 1500 s"), "no cap: the setting, as before"
    assert testrun._run_tests_host("mytool", tmp_path, 9000) == (False, "timeout 1500 s"), "a cap never lifts the setting"
    assert seen == [120, 1500, 1500]


def test_a_box_verdict_test_failure_is_cached_and_not_retested_each_pass(swarm_stack, tmp_path, monkeypatch):
    """A box failure the train accepts as final (no host recheck, so no '(host)' in the note) stays cached on the same main and branch."""
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "bv", [("b.txt", "b\n")])
    calls = []
    monkeypatch.setattr(M, "_run_tests", lambda cmd, wt, cap=None: (calls.append(cmd), (False, "1 failed in box; FAILED tests/test_b.py::test_b"))[1])
    now = time.time()
    M.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=now)
    assert train_state(root, "lane/bv-swarm")["state"] == "test-failed"
    out = M.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=now + 1)
    assert len(calls) == 1, out
    assert "test-failed on the same main and branch" in out, out
