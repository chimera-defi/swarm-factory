"""A brief whose own contract ends in a verdict with nothing changed is answered by that verdict, never a lane no-op. With no
verdict (empty log, crashed agent), for a merged brief and for a plain build, a no-change ending is still a no-op."""
import datetime as dt
import pytest
from conftest import lane, point_root

AUDIT = ("Open ask 904. Do its next step.\nStatus so far: " + "earlier notes on this ask, " * 40 + "\n"
         "First check the claimed receipts against git/files (read-only outside this worktree). If the next step is a code or test change "
         "in this swarm repo, make it. Otherwise change nothing and end with a verdict of at most 15 lines: receipts that hold or fail.\n")
RECHECK = ("Regression check for X ask 897. " + "What the ask said, " * 60 + "\nVerify the receipt is still on main and the behaviour still holds. "
           "Verdict at most 12 lines: holds / regressed, with the command. No new files.\n")
TOOLS = "$ cat ask.md\nverdict of at most 15 lines\n\x1b[0m"   # tool output that quotes the brief is not an answer
CASES = {
    "audit": (AUDIT, TOOLS + "Verdict: receipts mixed; the operator must act. Nothing committed.\n", False),
    "recheck": (RECHECK, "**holds**\n\n- 7 passed in 0.93s\n", False),
    "empty": (AUDIT, "", True),
    "quoted": (AUDIT, TOOLS, True),
    "crashed": (AUDIT, "Error: Agent error: The model ended its turn without a response.\n", True),
    "merged": ("Do these 2 briefs in order.\n## 1. a\n" + AUDIT + "## 2. b\nFix the parser.\n", "Verdict: a holds.\n", True),
    "plain": ("Fix the off-by-one bug in parser.py and commit the fix.\n", "Verdict: nothing changed\n", True),
}


@pytest.mark.parametrize("case", CASES)
def test_only_a_given_verdict_answers_a_verdict_brief(swarm_stack, case):
    brief, log, noop = CASES[case]
    root = (stack := swarm_stack({"free": lane(cap=3)})).root
    run = stack.load("run")
    from swarm import hooks
    from swarm.core import telemetry as T
    point_root(root, run); point_root(root, T)
    jid = "ffq-ask904-1226"
    (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
    (root / "out" / f"{jid}.free.log").write_text(log)
    assert T.brief_type(jid, brief) == "build"
    assert run.build_noop({"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}, "no-change", f"{jid}.free.log") is noop
    assert T.ok_noop_row(jid, brief, log_text=log) is noop
    seen = []
    hooks.run(jid, "build", "", log, brief, checks=[{"name": "empty_done", "check": lambda *a: seen.append(a)}])
    assert bool(seen) is noop
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    assert T.outcome(jid, "free", "ok", "no-change", now, now, [])["success"] == int(not noop)
    (root / "STATUS.tsv").write_text(f"{now:%Y-%m-%dT%H:%MZ}\tfree\t{jid}\tstart\n{now:%Y-%m-%dT%H:%MZ}\tfree\t{jid}\tok\tno-change\t10s\t{jid}.free.log\n")
    T.ingest_failures(now, {"free": {"model": "m"}}, hours=72)
    con = T.connect()
    assert [r[0] for r in con.execute("SELECT cause FROM failures")] == (["noop"] if noop else [])
    con.close()
