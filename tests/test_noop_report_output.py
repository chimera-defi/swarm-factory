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


def test_compact_and_final_message_output_contracts_are_not_lane_noops(swarm_stack, tmp_path):
    """Compact report budgets, exact-line judging contracts, final-message operational reports and no-commit-required
    verdicts are explicit answers: they are not lane noops when the job delivers them. Empty or wrong-shaped output stays noop."""
    stack = swarm_stack({"free": lane(cap=3)})
    root = stack.root
    run = stack.load("run")
    from swarm.core import telemetry as T
    point_root(root, run); point_root(root, T)

    repo = mkrepo(tmp_path / "repo")
    start = git(repo, "rev-parse", "HEAD").strip()
    table = repo / "data" / "tables" / "PERP_DEXES.md"
    table.parent.mkdir(parents=True)
    table.write_text("tradeXYZ deposits: new official URL\n")
    git(repo, "add", "data/tables/PERP_DEXES.md"); git(repo, "commit", "-q", "-m", "fix dead link")
    sha = git(repo, "rev-parse", "HEAD").strip()

    wallet = ("# Fix dead external links on walletradar.org\n"
              "Run bun scripts/check_external_links.js --tsv /tmp/external-links.tsv.\n"
              "For each dead or moved link replace it in data/tables or docs/site with the current official URL.\n"
              "Commit. Verdict: 15 lines, links fixed and links left with the reason. Do not commit the tsv.\n")
    wallet_log = (f"**Commit:** `{sha[:12]}` on `lane/walletradar-deadlinks-1231-swarm`.\n"
                  "**Links fixed (1):** tradeXYZ deposits moved to the current official URL.\n"
                  "**Tests run:** `bun vitest run tests/` -> 793 passed. The tsv was not committed.\n")

    landpass = ("You own landing for this repo now. Branches may already be merged, waiting on review, or blocked.\n"
                "Report in your final message, not in a file or commit: opened PR and head SHA, merged branch and sha per line, "
                "dropped with reason, left with what it waits for.\n")
    landpass_log = ("- Merged PR #598, branch lane/bugs-walletradar-swarm, merge commit `0b2a3f491`.\n"
                    "- Left PR #599: CI is still pending.\n"
                    "- Local `origin/main` checkout fast-forwarded; no commit was made in this lander worktree.\n")

    row = ("Finish ASKS 696. If its measure is met, close it; if not, do the next open step now, then add an asks note "
           "saying what is left and why. Verdict: at most 8 lines.\n")
    row_log = ("ASK 696 is not closed: its measure is not met, so I left a note instead of a receipt.\n"
               "- **Recorded:** added the note to row 696 and set its next check.\n"
               "- **Commits:** none. No code or REQUIREMENTS.md change, so the branch has no commit from this run.\n")

    judge = ("Score three answers to the same task. Do not commit. End with exactly three lines, then stop:\n"
             "X accept|reject repairs=N one-line reason\nY accept|reject repairs=N one-line reason\nZ accept|reject repairs=N one-line reason\n")
    judge_log = ("I checked the three candidates against the start commit and ran the repair tests.\n"
                 "X accept repairs=0 correct merge and passing tests.\n"
                 "Y accept repairs=0 same correct merge; wording is slightly ambiguous.\n"
                 "Z reject repairs=2 wrong file:line refs and absent branch handling.\n"
                 "box-speed tps=25.6\nbox-resources mem_kb=1700 cpu_s=211\n")

    wf = ("Review the supplied bay opening commit. Check node --test test/waterfront-opening.test.mjs.\n"
          "REPORT <=12 lines with SHA, findings and timings.\n")
    wf_log = ("SHA 50ab65ab56e79a655934eff453e085898576ec14 (base 146c807).\n"
              "Finding: brief does not reproduce here; commit 134c377 absent.\n"
              "Report committed as REPORT-wf-bay-read-1231.md.\n")

    positive = {
        "walletradar-deadlinks-1231": (wallet, wallet_log, f"commits=1 sha={sha[:7]} dirty=0", {"cwd": str(repo), "start": start}),
        "landpass2-walletradar-1231": (landpass, landpass_log, "no-change", {"cwd": "/w/repo"}),
        "row-696-finish-1231": (row, row_log, "no-change", {"cwd": "/w/repo"}),
        "judge1178b-repair-scan": (judge, judge_log, "no-change", {"cwd": "/w/repo"}),
        "wf-bay-read-1231": (wf, wf_log, f"commits=1 sha={sha[:7]} dirty=0", {"cwd": str(repo), "start": start}),
    }
    for jid, (brief, log, detail, extra) in positive.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "opts": {}, **extra}
        assert run.build_noop(task, detail, f"{jid}.free.log") is False, jid
        assert T.ok_noop_row(jid, brief, log_text=log) is False, jid

    commit_bounded = "Fix the parser bug and commit. Report under 5 lines: cause and proof.\n"
    exact_commit = "Fix the parser bug and commit. End with exactly two lines, then stop.\n"
    output_uncommitted = "Fix what is in this repo, with a test. Output: at most 20 lines: cause, what changed.\n"
    final_uncommitted = "Fix the parser bug. Report in your final message what changed.\n"
    negative = {
        "build-output-uncommitted": (output_uncommitted, "I inspected the parser.\nNo change was made.\n", "no-change"),
        "build-final-uncommitted": (final_uncommitted, "I inspected the parser.\nNo change was made.\n", "no-change"),
        "landpass2-empty-1231": (landpass, "", "no-change"),
        "judge1178b-short": (judge, "X accept repairs=0 correct.\nY accept repairs=0 correct.\n", "no-change"),
        "row-696-bare": (row, "The row holds.\n", "no-change"),
        "build-commit-missing": (commit_bounded, "I inspected the parser.\nNo change was made.\n", "no-change"),
        "walletradar-no-commit": (wallet, "I checked the dead links.\nNo commit was made.\n", "no-change"),
    }
    for jid, (brief, log, detail) in negative.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
        assert run.build_noop(task, detail, f"{jid}.free.log") is True, jid
        assert T.ok_noop_row(jid, brief, log_text=log) is True, jid


def test_landpass3_final_message_landing_report_is_not_a_lane_noop(swarm_stack):
    """landpass3-example-org-1231-retry-cont: its brief says 'run the tests and commit' and also 'report in your final
    message, not in a file or commit'. The final-message report is the answer, so the no-commit landing pass is not a noop."""
    stack = swarm_stack({"fireworks": lane(cap=3)})
    root = stack.root
    run = stack.load("run")
    from swarm.core import telemetry as T
    point_root(root, run); point_root(root, T)

    brief = ("Continue landpass3-example-org-1231-retry: finish the brief, run the tests and commit.\n"
             "Original brief:\nYou own landing for this repo now; follow its AGENTS.md / CLAUDE.md. 15 finished branches wait.\n"
             "Report in your final message, not in a file or commit: opened PR and head SHA, merged branch and sha per line, "
             "dropped with reason, left with what it waits for.\n")
    log = ("No code changes were needed this pass; branch `lane/landpass3-example-org-1231-retry-cont-swarm` stays at `e6395ea7`.\n\n"
           "**Already landed on main (verified, dropped via `swarm drop`):**\n"
           "- `supply-example-org-scripts-build-agent-spee-c2caf8-20261231` -> landed `82150cc3`\n\n"
           "**Left:**\n- `lane/hunt-example-org-t123113-retry-swarm` (head `7798182a`) waits for the train.\n\n"
           "**Opened PR:** none. **Merged this pass:** none.\n\n**Tests:** none run this pass.\n")
    jid = "landpass3-example-org-1231-retry-cont"
    (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: fireworks\n{brief}")
    (root / "out" / f"{jid}.fireworks.log").write_text(log)
    task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
    assert run.build_noop(task, "no-change", f"{jid}.fireworks.log") is False
    assert T.ok_noop_row(jid, brief, log_text=log) is False

    (root / "out" / f"{jid}.fireworks.log").write_text("")
    assert run.build_noop(task, "no-change", f"{jid}.fireworks.log") is True
    assert T.ok_noop_row(jid, brief, log_text="") is True

    jid = "fix-commit-final-report"
    fix_brief = ("Fix the parser bug and commit.\n"
                 "Report in your final message, not in a file or commit: cause and proof.\n")
    (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: fireworks\n{fix_brief}")
    (root / "out" / f"{jid}.fireworks.log").write_text(log)
    fix_task = {"id": jid, "brief": fix_brief, "cwd": "/w/repo", "opts": {}}
    assert run.build_noop(fix_task, "no-change", f"{jid}.fireworks.log") is True
    assert T.ok_noop_row(jid, fix_brief, log_text=log) is True


def test_negated_already_done_answer_stays_a_lane_noop(swarm_stack):
    """A negated already-done ending ("not already on main", "does not already exist", "no existing PR already
    matches") says the work is missing, not present: it is a lane noop on both the runner and telemetry, while the
    plain already-on-main answer stays an answer."""
    stack = swarm_stack({"free": lane(cap=3)})
    root = stack.root
    run = stack.load("run")
    from swarm.core import telemetry as T
    point_root(root, run); point_root(root, T)

    brief = "Fix the off-by-one bug in parser.py and commit the fix.\n"
    negated = {
        "neg-not-main": "The fix is not already on main.\n",
        "neg-not-carry": "main does not already carry the fix.\n",
        "neg-not-exist": "The fix does not already exist on main.\n",
        "neg-isnt-fixed": "It isn't already fixed.\n",
        "neg-not-done": "This is not already done; the bug is still there.\n",
        "neg-no-existing-pr": "No existing PR already matches: none was opened.\n",
        "neg-no-matching-pr": "There is no existing PR that matches.\n",
        "neg-not-merged": "Not already merged.\n",
    }
    for jid, log in negated.items():
        (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
        (root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
        assert run.build_noop(task, "no-change", f"{jid}.free.log") is True, jid
        assert T.ok_noop_row(jid, brief, log_text=log) is True, jid
        assert run.report_noop(f"{jid}.free.log") is False, jid   # the gates fallback must not read "not already merged/carry" as an answered no-change report either

    jid = "pos-already-main"
    (root / "done" / f"{jid}.md").write_text(f"cwd: /w/repo\nlane: free\n{brief}")
    (root / "out" / f"{jid}.free.log").write_text("Already on main \u2014 no changes made.\n")
    task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
    assert run.build_noop(task, "no-change", f"{jid}.free.log") is False
    assert T.ok_noop_row(jid, brief, log_text="Already on main \u2014 no changes made.\n") is False
