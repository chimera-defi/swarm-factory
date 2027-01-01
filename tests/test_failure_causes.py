# merged from test_failure_causes_1226.py
"""The causes behind the open swarm alarms of 26 Dec: reviews sent without their diff, memory kills, accepted no-change answers
filed as failures, misread failure details, and feedback rows held back by an older dropped brief."""
import datetime as dt
import json
import os
import types

import pytest

from conftest import git, lane, mkrepo, point_root
from fixtures_retry import boot, put_brief, rows_for
from swarm.core import jobproc, telemetry as T, telemetry_parse as tp


def _hamster(swarm_stack, tmp_path, monkeypatch, edit="two\n"):
    repo = mkrepo(tmp_path / "repo")
    a = git(repo, "rev-parse", "HEAD").strip()
    if edit: (repo / "a.txt").write_text(edit); git(repo, "commit", "-qam", "change")
    run = swarm_stack({"hamster": lane(tool="hamster", model="h/m", gateway="h", cap=2)}, repos={"public": [str(repo)]}).load("run")
    from swarm.core import worker
    ask = lambda body: worker._command("hamster", {"id": "rv-x", "cwd": str(repo), "brief": body, "opts": {}}, str(repo), body, 1200)
    return repo, a, run, ask


def test_a_hamster_review_carries_its_diff_or_is_not_sent(swarm_stack, tmp_path, monkeypatch):
    repo, a, run, ask = _hamster(swarm_stack, tmp_path, monkeypatch)
    head = git(repo, "rev-parse", "HEAD").strip()
    for end in ("HEAD", head):
        spec, err = ask(f"Independent review of commits {a}..{end} in this repo.")
        assert err is None and "DIFF:" in spec["cmd"][-1] and "+two" in spec["cmd"][-1] and "You have no checkout" in spec["cmd"][-1], end
        assert ask(f"Independent review of commits {head}..{end} in this repo.") == (None, ("ok", "no-change", "-")), "an empty range has nothing to review"
    monkeypatch.setattr(run, "HAMSTER_MAX", 10)
    spec, err = ask(f"Independent review of commits {a}..HEAD in this repo.")
    assert spec is None and err[0] == "subq_over" and int(err[1]) > 10, err


def test_a_review_whose_worktree_is_gone_reads_the_named_commit(swarm_stack, tmp_path, monkeypatch):
    repo, a, run, _ = _hamster(swarm_stack, tmp_path, monkeypatch)
    head = git(repo, "rev-parse", "HEAD").strip()
    body, opts = f"Independent review of commits {a}..HEAD in this repo.", {"repo": str(repo), "commit": head[:9]}
    cwd, text = run.rv_retarget("rv-x", str(tmp_path / "gone"), body, opts)
    assert cwd == str(repo) and f"{a}..{head}" in text and opts["at"] == head
    git(repo, "commit", "-q", "--allow-empty", "-m", "later")
    assert "+two" in run.subq_diff(cwd, text) and not run.rv_no_diff(cwd, text), "the pinned range is read as it stands"
    assert run.rv_retarget("fix-x", "/gone", body, dict(opts)) == ("/gone", body), "only a review is retargeted"
    with pytest.raises(AssertionError): run.rv_retarget("rv-x", "/gone", body, {"repo": str(repo), "commit": "deadbeef1"})


def test_a_memory_kill_of_a_child_leaves_the_job_alive_and_is_counted(swarm_stack, tmp_path):
    swarm_stack({"free": lane()}).load("run")
    from swarm.core import worker
    cmd = worker._wrap_cmd(["true"], "opencode", unit="u", mem="4G")
    assert "OOMPolicy=continue" in cmd and cmd.index("OOMPolicy=continue") < cmd.index("nice")
    (tmp_path / "memory.events").write_text("low 0\noom 3\noom_kill 2\noom_group_kill 0\n")
    assert jobproc.cgroup_oom_kills(tmp_path) == 2 and jobproc.cgroup_oom_kills(tmp_path / "none") == 0


def test_an_accepted_nochange_is_not_a_failure_but_an_unstamped_one_is(swarm_stack):
    root = swarm_stack({"free": lane(cap=3)}).root
    point_root(root, T)
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    stamp, rows = now.strftime("%Y-%m-%dT%H:%MZ"), []
    for jid, rec in (("sw-took-1", {"nochange_ok": 1}), ("sw-plain-1", {})):
        (root / "done" / f"{jid}.md").write_text("cwd: /w/repo\nlane: free\nFix the off-by-one bug in parser.py and commit the fix.\n")
        (root / "out" / f"{jid}.free.log").write_text("REPORT: nothing changed\n")
        (root / "out" / f"{jid}.free.json").write_text(json.dumps(rec))
        rows += [f"{stamp}\tfree\t{jid}\tstart", f"{stamp}\tfree\t{jid}\tok\tno-change\t10s\t{jid}.free.log"]
    (root / "STATUS.tsv").write_text("\n".join(rows) + "\n")
    T.ingest_failures(now, {"free": {"model": "m"}}, hours=72)
    con = T.connect(); got = con.execute("SELECT job, cause FROM failures").fetchall(); con.close()
    assert got == [("sw-plain-1", "noop")], got
    took, plain = (T.outcome(j, "free", "ok", "no-change", now, now, []) for j in ("sw-took-1", "sw-plain-1"))
    assert (took["ok"], took["success"], took["fail_cause"]) == (1, 1, None) and plain["fail_cause"] == "noop"


def test_a_file_the_brief_says_to_write_outside_the_worktree_is_its_output(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    out = tmp_path / "notes.md"; out.write_text("x")
    task = {"id": "sw-w", "cwd": str(tmp_path), "opts": {}, "t_start": os.stat(out).st_mtime - 5, "brief": f"Read the logs.\n- Write `{out}` with the counts.\n"}
    assert run.gates.named_output(task)
    assert not run.gates.named_output({**task, "t_start": os.stat(out).st_mtime + 5}), "an old file is not this run's output"
    assert not run.gates.named_output({**task, "brief": f"Do not touch {out}.\n"}), "a file merely named is not an ask"


def test_failure_details_name_the_failure():
    assert tp.last_error("Error: no such model\nbox-tokens: in=1 out=2\nbox-res: mem=3\n") == "Error: no such model"
    assert tp.classify("fail shared-checkout", "tracked=a.py", "", "sw-x") == ("shared_checkout", "swarm")


def test_an_older_dropped_brief_does_not_hold_its_successor(tmp_path, monkeypatch):
    from swarm.addons import feedback
    env = types.SimpleNamespace(fb_stems=lambda r: ["bf-fbab12cd-12261000-cont", "bf-fbab12cd-12250900", "bf-other-1"])
    monkeypatch.setattr(feedback.time, "time", lambda: dt.datetime(2026, 12, 26, tzinfo=dt.timezone.utc).timestamp())
    assert feedback.fb_brief_keys(tmp_path, env=env) == {"ab12cd": "bf-fbab12cd-12261000"}
    env.fb_stems = lambda r: ["bf-fbab12cd-12311000", "bf-fbab12cd-01020900"]
    monkeypatch.setattr(feedback.time, "time", lambda: dt.datetime(2027, 1, 2, tzinfo=dt.timezone.utc).timestamp())
    assert feedback.fb_brief_keys(tmp_path, env=env) == {"ab12cd": "bf-fbab12cd-01020900"}, "January follows December"


def test_bounce_reason_unknown_is_other_and_cwd_text_is_not_cwd_missing():
    from swarm import cli as sw
    assert sw.bounce_reason(["some unrecognised refusal"]) == "other"
    assert sw.bounce_reason(["PATH lookup failed: cannot run tool, log line mentions cwd"]) == "other"
    assert sw.bounce_reason(["PATH error in cwd:/x/bin"]) != "cwd_missing"
    assert sw.bounce_reason(["no cwd: header"]) == "cwd_missing"
    assert sw.bounce_reason(["cwd is not a directory: /nope"]) == "cwd_missing"
    assert sw.bounce_reason(["first two lines are cwd: then lane:"]) == "bad_format"
