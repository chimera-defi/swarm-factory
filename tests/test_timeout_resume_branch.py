"""ASKS 541: a job timeout must not drop work in progress — the -cont brief resumes the job's branch.

The timed-out job's commits stay on lane/<tid>-swarm; the continuation builds on them (its brief names the
branch's work) and lands with them, never a fresh branch off main."""
import os
import time

from conftest import git, lane, mkrepo
from fixtures_retry import boot, fake_opencode, put_brief, rows_for, worker_once

LANES = {
    "laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any"),
    "laneB": lane(tool="opencode", model="test/b", gateway="test", cap=1, privacy="any"),
}


def _ended(run, tid):
    for _ in range(100):
        if any(c[3] in ("ok", "fail") for c in rows_for(run, tid)):
            return True
        time.sleep(0.1)
    return False


def test_a_timeout_continuation_resumes_the_job_branch(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES, tuning={"max_attempts": 2})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo two >> a.txt\ngit add -A\ngit commit -qm half\nexit 124\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "t-res", repo, "Add two lines to a.txt and commit it.")
    worker_once(run, root, "laneA")
    cont = root / "queue" / "t-res-cont.md"
    assert cont.exists(), "timeout must save WIP as a -cont"
    text = cont.read_text()
    assert "lane/t-res-swarm" in text and "Continue t-res:" in text, text
    half = git(repo, "rev-parse", "lane/t-res-swarm").strip()
    assert git(repo, "log", "-1", "--format=%s", "lane/t-res-swarm").strip() == "half"

    fake_opencode(fake_bin, "echo three >> a.txt\ngit add -A\ngit commit -qm finish\nexit 0\n")
    (root / "STOP").unlink(missing_ok=True)
    worker_once(run, root, "laneB")
    assert _ended(run, "t-res"), rows_for(run, "t-res")
    assert any(c[3] == "ok" for c in rows_for(run, "t-res")), rows_for(run, "t-res")
    branches = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()
    kept = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads", "--contains", half).split()
    assert kept, branches
    assert any("half" in git(repo, "log", "--format=%s", b).split() and "finish" in git(repo, "log", "--format=%s", b).split()
               for b in kept)
    assert any("three" in git(repo, "show", f"{b}:a.txt") for b in kept)
