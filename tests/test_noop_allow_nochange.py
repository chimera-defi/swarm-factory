"""A brief whose own contract allows a no-change ending when nothing real is found (sweep/hunt 'none changed: stop
and report none', supply 'if it does not reproduce, say so and change nothing') makes the reported no-change the
answer: the runner and telemetry must stop filing `noop` failure rows and nothing retries it. A plain build brief
that changed nothing stays a lane no-op."""
import datetime as dt
import pytest
from conftest import lane, point_root

SWEEP = {
    "hunt-wr-1226": ("Bug hunt: take the single file with the most changes in the last day (git log --since=1.day --name-only; none changed: stop and report none). Find one real bug in it, reproduce it, fix it, commit.\n",
                     "REPORT: none changed in the window; nothing to hunt. No commit.\n"),
    "gaps-wr-1226": ("Gaps: of the files changed in the last 3 days, take the one touching money (none: stop and report none).\n",
                     "REPORT: no money-touching file changed; none found. Committed nothing.\n"),
    "supply-wr-1226": ("Module pass on parse.py: read it and its callers, then do the most useful one. Confirm the problem first; if it does not reproduce, say so and change nothing.\n",
                       "REPORT: the suspected bug does not reproduce on main; changed nothing.\n"),
}
PLAIN = ("Fix the off-by-one bug in parser.py and commit the fix.\n", "REPORT: nothing changed\n")


def test_allow_nochange_answer_is_not_a_lane_noop_on_either_side(swarm_stack):
    stack = swarm_stack({"free": lane(cap=3)})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)

    for jid, (brief, log) in {**SWEEP, "sw-plain-1": PLAIN}.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
        assert run.build_noop(task, "no-change", f"{jid}.free.log") is (jid == "sw-plain-1"), jid
        assert run.build_noop(task, "commits=0 dirty=0", f"{jid}.free.log") is (jid == "sw-plain-1"), jid


    from swarm.core import telemetry as T
    point_root(root, T)
    for jid, (brief, log) in SWEEP.items():
        assert T.ok_noop_row(jid, brief, log_text=log) is False, jid
    assert T.ok_noop_row("sw-plain-1", PLAIN[0], log_text=PLAIN[1]) is True

    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    stamp = now.strftime("%Y-%m-%dT%H:%MZ")
    rows = []
    for jid in SWEEP:
        rows += [f"{stamp}\tfree\t{jid}\tstart", f"{stamp}\tfree\t{jid}\tok\tno-change\t10s\t{jid}.free.log"]
    rows += [f"{stamp}\tfree\tsw-plain-1\tstart", f"{stamp}\tfree\tsw-plain-1\tok\tno-change\t10s\tsw-plain-1.free.log"]
    (root / "STATUS.tsv").write_text("\n".join(rows) + "\n")
    T.ingest_failures(now, {"free": {"model": "m"}}, hours=72)
    con = T.connect()
    fs = dict(con.execute("SELECT job, cause FROM failures").fetchall())
    con.close()
    assert fs == {"sw-plain-1": "noop"}, fs

    con = T.connect()
    for jid in SWEEP:
        con.execute("INSERT INTO failures (job, lane, cause, brief_id, ts) VALUES (?,?,?,?,?)",
                    (jid, "free", "noop", jid, stamp))
    con.commit(); con.close()
    T.ingest_failures(now, {"free": {"model": "m"}}, hours=72)
    con = T.connect()
    left = sorted(r[0] for r in con.execute("SELECT job FROM failures WHERE cause='noop'").fetchall())
    con.close()
    assert left == ["sw-plain-1"], left

    for jid, (brief, _log) in SWEEP.items():
        o = T.outcome(jid, "free", "ok", "no-change", now, now, [])
        assert o["ok"] == 1 and o["fail_cause"] is None, (jid, o)
