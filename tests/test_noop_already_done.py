"""An 'already done' answer (work already on main, an existing PR already matches, the file already exists in the
worktree) is the brief's answer, not a lane no-op: the runner and telemetry must agree and stop filing `noop` rows.
A plain build brief that changed nothing or could not find its files is still a lane no-op."""
import datetime as dt
import subprocess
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


def test_box_result_is_committed_when_the_repo_rejects_swarm_auto_messages(tmp_path):
    """A repo commit-msg hook (conventional header + trailer) must not leave box work staged and looking like no work."""
    from swarm.core import execute
    repo = tmp_path / "repo"; repo.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q")
    (repo / "a.txt").write_text("one\n"); g("add", "a.txt"); g("commit", "-qm", "start")
    hooks = repo / ".githooks"; hooks.mkdir()
    hook = hooks / "commit-msg"
    hook.write_text("#!/bin/sh\ngrep -Eq '^(fix|feat|chore|docs|test): ' \"$1\" || { echo 'Invalid commit header format' >&2; exit 1; }\n")
    hook.chmod(0o755)
    g("config", "core.hooksPath", ".githooks")
    head = g("rev-parse", "HEAD")
    (repo / "b.txt").write_text("box work\n"); g("add", "b.txt")
    execute.commit_all(str(repo), {"brief": "edit b.txt and commit"}, "sandbox result of bx-1")
    assert g("rev-parse", "HEAD") != head, "box work was left staged (the runner would call it no work)"
    assert g("log", "-1", "--format=%s") == "sandbox result of bx-1"


def test_a_failing_pre_commit_hook_blocks_the_commit_and_raises(tmp_path):
    """A pre-commit hook that rejects a secret must not be bypassed by the commit-msg fallback."""
    from swarm.core import execute
    repo = tmp_path / "repo"; repo.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q")
    (repo / "a.txt").write_text("one\n"); g("add", "a.txt"); g("commit", "-qm", "start")
    hooks = repo / ".githooks"; hooks.mkdir()
    hook = hooks / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'secret detected in diff' >&2\nexit 1\n")
    hook.chmod(0o755)
    g("config", "core.hooksPath", ".githooks")
    head = g("rev-parse", "HEAD")
    (repo / "b.txt").write_text("secret\n")
    with pytest.raises(RuntimeError, match="secret detected in diff"):
        execute.commit_all(str(repo), {"brief": "edit b.txt"}, "sandbox result of bx-2")
    assert g("rev-parse", "HEAD") == head, "pre-commit failed but a commit was still made"
    assert "b.txt" in g("status", "--porcelain"), "the work must stay in the worktree"


def test_box_own_commit_message_is_reused(swarm_stack, tmp_path, monkeypatch):
    """When the box committed its own work, the host commit keeps that full message (body and trailers)."""
    import test_box_job as tb
    make_repo = tb._repo_with_worktree
    def two_commits(tmp_path):
        repo, wt = make_repo(tmp_path)
        (repo / "c.txt").write_text("c\n"); tb._git(repo, "add", "-A"); tb._git(repo, "commit", "-qm", "second")
        tb._git(wt, "merge", "-q", "--ff-only", "main")
        return repo, wt
    monkeypatch.setattr(tb, "_repo_with_worktree", two_commits)
    msg = "fix(hook): box own subject\n\nBody line.\n\nCo-Authored-By: Box <box@example.com>"
    cmd = ("git checkout -qb own-work HEAD~1 && echo new > b.txt && git add b.txt && "
           "git commit -qm 'fix(hook): box own subject' -m 'Body line.' -m 'Co-Authored-By: Box <box@example.com>' && git rev-parse HEAD")
    out, wt, _log = tb._own_commit_box(swarm_stack, tmp_path, monkeypatch, cmd)
    got = subprocess.run(["git", "-C", str(wt), "log", "-1", "--format=%B"], capture_output=True, text=True, check=True).stdout
    assert out[0] == "ok", out
    assert (wt / "b.txt").read_text() == "new\n"
    assert got.strip() == msg, got

def test_report_briefs_are_not_lane_noops_even_without_a_commit(swarm_stack):
    """A brief whose answer is a report (named output, TSV verdicts, report-only declaration) is not a lane no-op."""
    from swarm.core import telemetry as T, config as C
    stack = swarm_stack({"free": lane(cap=3)})
    root = stack.root
    point_root(root, T)
    rgx = C.report_only
    assert rgx("bl-x", "Write the TSV to /tmp/x.tsv. Do NOT delete or move any ref, do not merge, do not push to main.\n")
    assert rgx("ask-x", "Read only: do not edit ledgers, post or deploy anything.\n")
    assert not rgx("code-x", "Fix the parser so its read-only cache stays correct; add a test and commit.\n"), "a code brief mentioning read-only is not report-only"
    out_brief = "cwd: /w/repo\nlane: free\noutput: /tmp/report.md\nReconcile the rows and write the report.\n"
    (root / "done" / "ask-1.md").write_text(out_brief)
    assert T._noop_ok("ask-1", out_brief, "", expect_noop=False)
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    for ev in ("noop", "no_work"):
        o = T.outcome("ask-1", "free", ev, "no-change", now, now, [])
        assert o["ok"] == 1 and o["fail_cause"] is None, (ev, o)
    plain = "cwd: /w/repo\nlane: free\nFix the parser bug.\n"
    (root / "done" / "plain-1.md").write_text(plain)
    assert not T._noop_ok("plain-1", plain, "", expect_noop=False)
    o2 = T.outcome("plain-1", "free", "noop", "no-change", now, now, [])
    assert o2["ok"] == 0 and o2["fail_cause"] == "noop", o2


def test_a_rulings_brief_with_rows_missing_is_not_done_because_one_row_says_already_there(swarm_stack):
    stack = swarm_stack({"free": lane(cap=3)}); root = stack.root; run = stack.load("run"); point_root(root, run)
    from swarm.core import telemetry as T
    point_root(root, T)
    brief = "Rule on 2 old branches and port what master still lacks: one row per branch, all 2, between TSV-BEGIN and TSV-END.\n"
    task = {"id": "residue-x-1-1223", "brief": brief, "cwd": "/w/repo", "opts": {}}
    for n, noop in ((1, True), (2, False)):
        log = "TSV-BEGIN\n" + "".join(f"lane/{i}\tabc1234\tin-main\trun.py:1\talready there\n" for i in range(n)) + "TSV-END\n"
        (root / "out" / "a.log").write_text(log)
        assert run.build_noop(task, "no-change", "a.log") is noop, n
        assert T.ok_noop_row(task["id"], brief, log_text=log) is noop, n
