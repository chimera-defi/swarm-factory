"""A no_work that ends in under 30 s never really tried: it spends no lane attempt, the next try goes to a
lane of another family, and the free retries are bounded so the bounce cannot loop forever."""
import pathlib
import pytest
from conftest import lane, mkrepo
from fixtures_retry import boot, fake_opencode, put_brief, rows_for, states, worker_once


def fam_lane(name, gateway, model):
    return lane(tool="opencode", model=model, gateway=gateway, cap=1, privacy="any")


LANES = {
    "laneA": fam_lane("laneA", "gwA", "test/a"),
    "laneB": fam_lane("laneB", "gwB", "test/b"),
    "laneC": fam_lane("laneC", "gwA", "test/c"),   # same family as laneA
}


def test_a_fast_no_work_spends_no_attempt_and_the_retry_goes_to_another_family(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "exit 0\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "fx-nowork", repo, "Fix the off-by-one bug in parser.py and commit the fix.")
    worker_once(run, root, "laneA")

    assert "no_work" in states(run, "fx-nowork") or "noop" in states(run, "fx-nowork"), states(run, "fx-nowork")
    base = run.base("fx-nowork")
    assert not run.tried.get(base), "a fast no_work must not spend a lane attempt"
    assert run.fast_tried.get(base) == {"laneA"}, run.fast_tried
    retry = root / "queue" / "fx-nowork-retry.md"
    assert retry.exists(), "it must be requeued once as -retry"
    text = retry.read_text()
    assert "lane: laneB" in text, text   # another family (laneC shares laneA's gateway), never laneC
    run.load_tried()
    assert not run.tried.get(base) and run.fast_tried.get(base) == {"laneA"}, "a restart must keep it attempt-free"


def test_free_fast_no_work_bounces_are_bounded_and_the_third_spends_its_attempt(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "exit 0\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "fx-bounce", repo, "Fix the off-by-one bug in parser.py and commit the fix.")
    base = run.base("fx-bounce")
    for lane_name in ("laneA", "laneB", "laneC"):
        worker_once(run, root, lane_name)
    assert run.tried.get(base) == {"laneC"}, run.tried   # two free bounces, the third spends the attempt
    stuck = (root / "STUCK.md").read_text() if (root / "STUCK.md").exists() else ""
    assert "fx-bounce" in stuck, stuck
