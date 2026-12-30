"""A brief that asks for a bounded report/output/verdict answer is answered by that output, not a lane no-op:
a markdown report commit on a brief naming code paths, and a verdict-only answer to a "Verdict under N lines"
brief, count as work on both the runner and telemetry. A plain build brief that changed nothing stays a no-op."""
from conftest import git, lane, mkrepo, point_root

REPORT = ("Cut tidy CPU when main has moved.\nsrc/swarm/ops_loop.py is slow; profile and fix that one only.\n"
          "Commit; report under 15 lines.\n")
OUTPUT = ("Find why the free lane fails; read src/swarm/core/worker.py.\nFix what is in this repo, with a test.\n"
          "Output: at most 20 lines: cause with evidence, what changed.\n")
VERDICT = ("Add diagnostics for tests/test_install.py flake; reproduce and fix the real cause.\nVerdict under 8 lines.\n")
PLAIN = "Fix the off-by-one bug in parser.py and commit the fix.\n"
DRAIN = ("Drain the land rows of `swarm unlanded`; owners are in ~/.config/crss/routing.json.\n"
         "Delete no unlanded work. Verdict: one line per row id: landed/queued/already on main/owner.\n")


def test_report_output_and_verdict_brief_answers_are_not_lane_noops(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    root = stack.root
    run = stack.load("run")
    from swarm.core import telemetry as T
    point_root(root, run); point_root(root, T)

    repo = mkrepo(tmp_path / "repo")
    start = git(repo, "rev-parse", "HEAD").strip()
    (repo / "REPORT.md").write_text("profile report\n")
    git(repo, "add", "REPORT.md"); git(repo, "commit", "-q", "-m", "report")
    got = "commits=1 sha=abc dirty=0"

    accepted = {
        "fx-tidy-cpu2-1228": (REPORT, got, "I made no code change; committed a report instead.\n"),
        "bf-free-402-1228": (OUTPUT, got, "Report commit: abc1234. Cause confirmed.\n"),
        "bf-916-installflake2-1228": (VERDICT, "no-change", "**Verdict: does not reproduce on HEAD.**\n"),
        "drain-land-rows-915-1229": (DRAIN, got, "Drain done \u2014 report committed as `ef5a92ba4d` on `lane/x-swarm`.\n"),
    }
    for jid, (brief, detail, log) in accepted.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "cwd": str(repo), "start": start, "opts": {}}
        assert run.build_noop(task, detail, f"{jid}.free.log") is False, jid
        assert T.ok_noop_row(jid, brief, log_text=log) is False, jid

    jid = "sw-plain-1"
    (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{PLAIN}")
    (root / "out" / f"{jid}.free.log").write_text("REPORT: nothing changed\n")
    assert run.build_noop({"id": jid, "brief": PLAIN, "cwd": str(repo), "start": start, "opts": {}}, got, f"{jid}.free.log") is True
    assert T.ok_noop_row(jid, PLAIN, log_text="REPORT: nothing changed\n") is True

    jid = "fx-tidy-empty-1228"
    (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{REPORT}")
    (root / "out" / f"{jid}.free.log").write_text("")
    assert run.build_noop({"id": jid, "brief": REPORT, "cwd": "/w/repo", "opts": {}}, "no-change", f"{jid}.free.log") is True
    assert T.ok_noop_row(jid, REPORT, log_text="") is True

    for jid, (brief, log) in {
        "fx-tidy-crash-1228": (REPORT, "Error: box crashed before commit\n"),
        "bf-free-crash-1228": (OUTPUT, "Error: box crashed before commit\n"),
        "bf-916-crash-1228": (VERDICT, "Error: box crashed before commit\n"),
    }.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        assert run.build_noop({"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}, "no-change", f"{jid}.free.log") is True, jid
        assert T.ok_noop_row(jid, brief, log_text=log) is True, jid

    jid = "bf-916-prose-1228"
    (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{VERDICT}")
    (root / "out" / f"{jid}.free.log").write_text("The old parser holds the same output.\n")
    assert run.build_noop({"id": jid, "brief": VERDICT, "cwd": "/w/repo", "opts": {}}, "no-change", f"{jid}.free.log") is True
    assert T.ok_noop_row(jid, VERDICT, log_text="The old parser holds the same output.\n") is True


def test_no_commit_verdict_and_report_answers_are_not_lane_noops(swarm_stack):
    """A no-commit brief that asks for a bounded verdict/report is answered by its final text; a quoted check timeout
    inside that answer is not a crash ending, while a real crash ending and a bare prose hold stay lane noops."""
    stack = swarm_stack({"free": lane(cap=3)})
    root = stack.root
    run = stack.load("run")
    from swarm.core import telemetry as T
    point_root(root, run); point_root(root, T)

    no_commit = ("Refresh the draft. Write ONE new file, /tmp/draft.md. Edit nothing else. No commit.\n"
                 "VERDICT (max 20 lines): path and sha256, values checked.\n")
    verdict_answer_log = "VERDICT\n1. File: /tmp/draft.md; sha256 abc; 12 lines.\n2. 245 checks, 0 mismatches.\n"
    retry_log = ("File: `/tmp/draft.md`\nSHA-256: `abc`\nCheck: `python3 verify.py`\n"
                 "Result: 245 checks, 0 mismatches.\nNo commit, per the explicit brief.\n")
    astra = ("Codex is off. Leave others' uncommitted files as they are: do not commit, stash or revert them.\n"
             "Output: verdict under 20 lines (pass/fail per check with the command), defects with file:line.\n")
    astra_log = ("The checks ran.\n`crossings.py` failed at its first step: `systole start` timed out after 140 seconds.\n"
                 "Verdict: partial pass, crossings blocked by the host, no defects found.\n"
                 "**Defects with file:line:** none reproduced.\n**Usable outcome:** the report above.\n")
    drain = ("Drain unlanded branch lane/x-swarm. First check whether main already has its work; if so say drop "
             "with the main sha. First line VERDICT: land|drop with the reason.\n")
    drain_log = "VERDICT: drop — main already has the lane's work.\n"
    accepted = {
        "st-ye-verdict": (no_commit, verdict_answer_log),
        "st-ye-retry": (no_commit, retry_log),
        "astra-blocked": (astra, astra_log),
        "drain-already": (drain, drain_log),
    }
    for jid, (brief, log) in accepted.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
        assert run.build_noop(task, "no-change", f"{jid}.free.log") is False, jid
        assert T.ok_noop_row(jid, brief, log_text=log) is False, jid

    rejected = {
        "st-ye-crash": (no_commit, "Error: box crashed before commit\n"),
        "astra-crash": (astra, "Error: box crashed before commit\n"),
        "verdict-prose": (VERDICT, "The old parser holds the same output.\n"),
        "build-empty": ("Deliver Foundry.h and return a verdict up to 18 lines.\n", ""),
    }
    for jid, (brief, log) in rejected.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
        assert run.build_noop(task, "no-change", f"{jid}.free.log") is True, jid
        assert T.ok_noop_row(jid, brief, log_text=log) is True, jid
