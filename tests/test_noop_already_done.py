"""An 'already done' answer (work already on main, an existing PR already matches, the file already exists in the
worktree) is the brief's answer, not a lane no-op: the runner and telemetry must agree and stop filing `noop` rows.
A plain build brief that changed nothing or could not find its files is still a lane no-op."""
import datetime as dt
import pytest
from conftest import lane, point_root

ALREADY = {
    "wr-port-tablecell-1224": ("Port commit 094649a onto main.\n",
        "Already on main \u2014 no changes made.\n"),
    "desk-a-seal-counter-1224b": ("Update the seal counter on the research page and commit.\n",
        "The open PR 591 already matches the re-derived ledger totals.\n"
        "Verdict: LAND (existing PR, nothing new opened or merged)\n"),
    "wr-announce-1224": ("Write the article articles/new-categories-2026-12.md.\n",
        "NOCHANGE \u2014 the requested article already exists in the worktree.\n"
        "- articles/new-categories-2026-12.md is already present in full.\n"),
}
PLAIN = ("Fix the off-by-one bug in parser.py and commit the fix.\n",
         "REPORT: nothing changed\n")


def test_already_present_answer_is_not_a_lane_noop_on_either_side(swarm_stack):
    stack = swarm_stack({"free": lane(cap=3)})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)

    for jid, (brief, log) in {**ALREADY, "sw-plain-1": PLAIN}.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}

    for jid, (brief, _log) in ALREADY.items():
        task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
        assert run.build_noop(task, "no-change", f"{jid}.free.log") is False, jid
        assert run.build_noop(task, "commits=1 sha=abc dirty=0", f"{jid}.free.log") is False, jid

    plain = {"id": "sw-plain-1", "brief": PLAIN[0], "cwd": "/w/repo", "opts": {}}
    assert run.build_noop(plain, "no-change", "sw-plain-1.free.log") is True
    (root / "out" / "notfound.free.log").write_text("REPORT: could not find parser.py\n")
    assert run.build_noop(plain, "no-change", "notfound.free.log") is True
    (root / "out" / "mixed.free.log").write_text("already exists in the worktree\ncould not find parser.py\n")
    assert run.build_noop(plain, "no-change", "mixed.free.log") is True

    from swarm.core import telemetry as T
    point_root(root, T)
    for jid, (brief, log) in ALREADY.items():
        assert T.ok_noop_row(jid, brief, log_text=log) is False, jid
    assert T.ok_noop_row("sw-plain-1", PLAIN[0], log_text=PLAIN[1]) is True

    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    stamp = now.strftime("%Y-%m-%dT%H:%MZ")
    rows = []
    for jid in ALREADY:
        rows += [f"{stamp}\tfree\t{jid}\tstart", f"{stamp}\tfree\t{jid}\tok\tno-change\t10s\t{jid}.free.log"]
    rows += [f"{stamp}\tfree\tsw-plain-1\tstart", f"{stamp}\tfree\tsw-plain-1\tok\tno-change\t10s\tsw-plain-1.free.log"]
    (root / "STATUS.tsv").write_text("\n".join(rows) + "\n")
    T.ingest_failures(now, {"free": {"model": "m"}}, hours=72)
    con = T.connect()
    fs = dict(con.execute("SELECT job, cause FROM failures").fetchall())
    con.close()
    assert fs == {"sw-plain-1": "noop"}, fs

    # historical noop rows for already-done answers are removed on the next ingest too
    con = T.connect()
    for jid in ALREADY:
        con.execute("INSERT INTO failures (job, lane, cause, brief_id, ts) VALUES (?,?,?,?,?)",
                    (jid, "free", "noop", jid, stamp))
    con.commit(); con.close()
    T.ingest_failures(now, {"free": {"model": "m"}}, hours=72)
    con = T.connect()
    left = sorted(r[0] for r in con.execute("SELECT job FROM failures WHERE cause='noop'").fetchall())
    con.close()
    assert left == ["sw-plain-1"], left

    for jid, (brief, _log) in ALREADY.items():
        o = T.outcome(jid, "free", "ok", "no-change", now, now, [])
        assert o["ok"] == 1 and o["fail_cause"] is None, (jid, o)
        assert T.status_nochange(["t", "free", jid, "ok", "no-change", "10s", f"{jid}.free.log"]) is False
