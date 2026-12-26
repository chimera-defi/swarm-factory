"""fb-00742c: a review asks whether the asked thing was done first, and a host run blocked on missing inputs never ends ok."""
import pathlib

from conftest import lane, mkrepo
from fixtures_retry import boot, fake_opencode, put_brief, rows_for, states, worker_once


def test_review_ask_asks_whether_the_asked_thing_was_done_first():
    from swarm.core import history as sr
    ask = sr.RV_ASK.lower()
    assert "was the asked thing done" in ask
    assert ask.index("was the asked thing done") < ask.index("read the diff")


def test_host_blocked_report_never_ends_ok_and_stops_after_one_retry(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack({"laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any")})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo 'BLOCKED: NO HOST DATA' | tee report.md\ngit add -A\ngit -c user.name=t -c user.email=t@t commit -qm report\nexit 0\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "blind", repo, "Sweep the branches and write REPORT.md.\n", extra="output: report.md\nreview: none\n")

    worker_once(run, root, "laneA")
    from swarm.core import history as sr
    assert "ok" not in states(run, "blind"), states(run, "blind")
    assert sr.report_outcome(rows_for(run, "blind")[-1]) != "ok"
    assert (root / "queue" / "blind-retry.md").exists(), "a blocked host run gets one retry, not ok"

    worker_once(run, root, "laneA")
    assert "fail blocked" in states(run, "blind"), states(run, "blind")
    assert sr.report_outcome(rows_for(run, "blind")[-1]) == "fail"
    assert not list((root / "queue").glob("blind*")), "the retry must stop, never keep looping"
