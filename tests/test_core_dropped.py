"""Dropped work: what counts as lost, what is requeued, and what a drop needs."""
import os
import subprocess
import sys
import time

import pytest

from conftest import REPO, git, lane, mkrepo


def _root(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    repo = mkrepo(tmp_path / "repo")
    (st.root / "LAND_READY.tsv").write_text("")
    return st.root, repo


def _brief(root, place, tid, repo):
    (root / place).mkdir(exist_ok=True)
    (root / place / f"{tid}.md").write_text(f"cwd: {repo}\nlane: any\nfix {tid}\n")


def test_only_proven_or_deliberate_drops_are_closed(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    git(repo, "checkout", "-qb", "lane/new-swarm")
    (repo / "n").write_text("n")
    git(repo, "add", "n")
    git(repo, "commit", "-qm", "n")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "land new", "lane/new-swarm")
    sha = git(repo, "rev-parse", "HEAD").strip()[:8]
    for tid in ("old", "new", "fail", "rvb-b"):
        _brief(root, "done", tid, repo)
    (root / "dropped.tsv").write_text(
        "lane/old-swarm\tsuperseded-by:new\tnew\n"
        "lane/fail-swarm\tsuperseded-by:fail2\tfail2\n"
        "lane/op-swarm\toperator: obsolete\t\n"
        f"lane/notyet-swarm\trejected: not yet merged at {sha}\t\n"
        "lane/rvb-b-swarm\trejected: tests failed\t\n")   # a review is never bought again
    (root / "STATUS.tsv").write_text(time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()) + "\tplain\tfail2\tfail rc=1\tboom\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    got = {r["brief"]: r["class"] for r in classify_dropped(root, cache={})}
    assert got == {"old": "replaced-landed", "fail": "LOST", "op": "operator", "notyet": "LOST", "rvb-b": "closed"}


@pytest.mark.parametrize("why,expect", [
    ("rejected: README on main already links that article by=ah_land-repos-1223", "replaced-landed"),
    ("rejected:judge trial branch adds report files and a REQUIREMENTS row only (git diff main...branch), no code or tests by=ah_land-repos-1223", "closed"),
    ("rejected: no code yet, still needs the fix", "LOST"),
    ("rejected: no code or tests yet, still needs the fix", "LOST"),
    ("rejected: report files are not the only change, still needs the fix", "LOST"),
])
def test_terminal_rejected_reasons_do_not_spawn_redo(swarm_stack, tmp_path, why, expect):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "t1", repo)
    (root / "dropped.tsv").write_text(f"lane/t1-swarm\t{why}\t\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    got = {r["brief"]: r["class"] for r in classify_dropped(root, cache={})}
    assert got == {"t1": expect}


def test_lost_work_is_requeued_once_and_a_vetoed_drop_never(swarm_stack, tmp_path, monkeypatch):
    root, repo = _root(swarm_stack, tmp_path)
    from swarm import ops_loop as o
    rows = []
    for tid, why in [*((f"lost{i}", "rejected: tests failed") for i in range(4)),
                     ("veto", "operator: do not build"), ("void", "void")]:
        _brief(root, "done", tid, repo)
        rows.append(f"lane/{tid}-swarm\t{why}\t\n")
    (root / "dropped.tsv").write_text("".join(rows))
    adds = []

    def add(*a):
        adds.append(a[3])
        (root / "queue" / f"{a[3]}.md").write_text(open(a[1]).read())
        return 0, "queued"

    monkeypatch.setattr(o, "ROOT", root)
    monkeypatch.setattr(o, "DRY", False)
    monkeypatch.setattr(o, "swarm", add)
    monkeypatch.setattr(o, "post", lambda *a, **k: True)
    monkeypatch.setattr(o.recipient, "resolve", lambda *a, **k: "asker")
    state, now = {}, time.time()
    for i in range(3):
        o.drops_neverland(state, now + i)
        if i == 0:
            assert len(adds) == 3, "capped per pass"
    assert sorted(adds) == [f"lost{i}-again" for i in range(4)]


def test_a_job_its_own_asker_rejects_is_not_redone(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    (root / "done").mkdir(exist_ok=True)
    status = ""
    for tid, asker, who in (("mine", "desk-1", "ah_desk-1"), ("theirs", "desk-1", "ah_other"), ("nobody", "", "ah_desk-1"),
                            ("tool", "run:ah_desk-1", "ah_desk-1"), ("later", "desk-1", "ah_desk-1")):
        by = f"by: {asker}\n" if asker else ""
        (root / "done" / f"{tid}.md").write_text(f"cwd: {repo}\nlane: any\n{by}fix {tid}\n")
        status += f"{time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())}\t-\t{tid}\tdropped\trejected:incomplete\tby={who}\n"
    (root / "STATUS.tsv").write_text(status)
    (root / "dropped.tsv").write_text("".join(f"lane/{t}-swarm\trejected:{why}\t\n" for t, why in (
        ("mine", "incomplete"), ("theirs", "incomplete"), ("nobody", "incomplete"), ("tool", "incomplete"), ("later", "wrong"))))
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    got = {r["brief"]: r["class"] for r in classify_dropped(root, cache={})}
    assert got == {"mine": "closed", "theirs": "LOST", "nobody": "LOST", "tool": "closed", "later": "LOST"}   # later: the status row is about another drop


def test_dropping_superseded_work_keeps_a_review_branch_with_unlanded_fix_commits(swarm_stack, tmp_path, monkeypatch):
    root, repo = _root(swarm_stack, tmp_path)
    for branch, start, name in (("lane/s1-swarm", "main", "build.py"), ("lane/rv-s1-swarm", "lane/s1-swarm", "fix.py"), ("lane/rv2-s1-swarm", "lane/s1-swarm", "REPORT.md")):
        git(repo, "checkout", "-qb", branch, start)
        (repo / name).write_text(branch + "\n")
        git(repo, "add", name)
        git(repo, "commit", "-qm", branch)
        git(repo, "checkout", "-q", "main")
    for tid in ("s1", "s2"):
        _brief(root, "queue", tid, repo)
    r = subprocess.run([sys.executable, str(REPO / "swarm"), "drop", "s1", "--why", "superseded-by:s2"], capture_output=True, text=True, env=dict(os.environ))
    assert r.returncode == 0 and "lane/rv-s1-swarm kept open" in r.stdout, r.stdout + r.stderr
    closed = (root / "dropped.tsv").read_text()
    assert "lane/s1-swarm\t" in closed and "lane/rv2-s1-swarm\t" in closed and "lane/rv-s1-swarm\t" not in closed

    from swarm.core.landing import ready
    monkeypatch.setattr(ready, "ROOT", root)
    rows = ready.rows([str(repo)])
    assert [(r[1], r[5]) for r in rows] == [("lane/rv-s1-swarm", "")]
    assert "dropped build" in rows[0][6]
    (root / "out" / "rv-s1.plain.log").write_text("VERDICT: land\n")
    assert ready.rv_land_candidates(root, [repo], None) == []
    git(repo, "merge", "--ff-only", "lane/s1-swarm")
    assert [(r[1], r[5]) for r in ready.rows([str(repo)])] == [("lane/rv-s1-swarm", "READY")]


@pytest.mark.parametrize("port", ["adapted", "squashed", "cherry"])
def test_review_fix_already_on_main_is_closed(swarm_stack, tmp_path, port):
    root, repo = _root(swarm_stack, tmp_path)
    branch = "lane/rv2-s1-swarm"
    git(repo, "checkout", "-qb", "lane/s1-swarm")
    (repo / "build.py").write_text("build")
    git(repo, "add", "build.py")
    git(repo, "commit", "-qm", "build")
    git(repo, "checkout", "-qb", branch)
    for value in ("one", "two"):
        (repo / "fix.py").write_text(value)
        git(repo, "add", "fix.py")
        git(repo, "commit", "-qm", value)
    git(repo, "checkout", "-q", "main")
    if port == "cherry":
        git(repo, "cherry-pick", branch + "~1", branch)
    elif port == "adapted":
        for rev in (branch + "~1", branch):
            (repo / "fix.py").write_text("adapted " + rev)
            git(repo, "add", "fix.py")
            git(repo, "commit", "-qC", rev)
    else:
        (repo / "fix.py").write_text("two")
        git(repo, "add", "fix.py")
        git(repo, "commit", "-qm", "squashed")
    if port == "cherry":
        (repo / "fix.py").write_text("later edit")
        git(repo, "commit", "-qam", "later")
    for tid in ("s1", "s2"):
        _brief(root, "queue", tid, repo)
    subprocess.run([sys.executable, str(REPO / "swarm"), "drop", "s1", "--why", "dup-of:s2"], check=True)
    assert branch + "\t" in (root / "dropped.tsv").read_text()


def test_swarm_drop_needs_a_structured_reason(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "queue", "b1", repo)

    def drop(why):
        return subprocess.run([sys.executable, str(REPO / "swarm"), "drop", "b1", "--why", why],
                              capture_output=True, text=True, env=dict(os.environ))

    assert drop("operator").returncode != 0 and (root / "queue" / "b1.md").exists()
    assert drop("void").returncode != 0 and (root / "queue" / "b1.md").exists()
    ok = drop("operator: duplicate")
    assert ok.returncode == 0 and (root / "done" / "b1.md").exists(), ok.stderr
    assert "lane/b1-swarm\toperator: duplicate" in (root / "dropped.tsv").read_text()
    _brief(root, "queue", "b2", repo)
    r = subprocess.run([sys.executable, str(REPO / "swarm"), "drop", "b2", "--why", "void: hold for the freeze"], capture_output=True, text=True, env=dict(os.environ))
    assert r.returncode == 0 and (root / "done" / "b2.md").exists(), r.stderr
    assert "lane/b2-swarm\tvoid: hold for the freeze" in (root / "dropped.tsv").read_text()


def test_dropping_an_ended_job_takes_its_waiting_continuation_along(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    (root / "STATUS.tsv").write_text("2026-12-24T13:14Z\tplain\tj1\tfail rc=124\tcommits=5\t2026-12-24T13:14Z\n")
    for tid in ("j1-cont", "j1-more"):
        _brief(root, "queue", tid, repo)
    r = subprocess.run([sys.executable, str(REPO / "swarm"), "drop", "j1", "--why", "void (hold)"], capture_output=True, text=True, env=dict(os.environ))
    assert r.returncode == 0, r.stderr
    assert [p.stem for p in (root / "queue").glob("*.md")] == ["j1-more"] and "lane/j1-cont-swarm\tvoid" in (root / "dropped.tsv").read_text()


def test_rejecting_an_ended_job_drops_its_lane_and_rv_branches(swarm_stack, tmp_path):
    """swarm drop <id> --why rejected:... closes lane/<id>-swarm and its rv-/rv2- review branches."""
    root, repo = _root(swarm_stack, tmp_path)
    (root / "STATUS.tsv").write_text("2026-12-24T13:14Z\tplain\tstrat-lane-1226\tfail rc=124\tcommits=5\t2026-12-24T13:14Z\n")
    r = subprocess.run([sys.executable, str(REPO / "swarm"), "drop", "strat-lane-1226", "--why", "rejected:tests-fail"],
                       capture_output=True, text=True, env=dict(os.environ))
    assert r.returncode == 0, r.stderr
    rows = (root / "dropped.tsv").read_text().splitlines()
    for name in ("lane/strat-lane-1226-swarm", "lane/rv-strat-lane-1226-swarm", "lane/rv2-strat-lane-1226-swarm"):
        assert any(row.split("\t")[0] == name for row in rows), (name, rows)


def test_a_landed_claim_with_unmerged_files_is_refused(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    from swarm.core import history
    sha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-qb", "lane/x-swarm")
    assert history.validate_why("landed:" + sha, str(repo), ["lane/x-swarm"])[0]
    (repo / "c").write_text("c")
    git(repo, "add", "c")
    git(repo, "commit", "-qm", "real work")
    assert not history.validate_why("landed:" + sha, str(repo), ["lane/x-swarm"])[0]
    assert not history.validate_why("landed:" + "0" * 40, str(repo))[0]


def test_a_half_ported_branch_is_still_lost_work(swarm_stack, tmp_path, monkeypatch):
    root, repo = _root(swarm_stack, tmp_path)
    from swarm.core.landing import proof
    monkeypatch.setattr(proof, "ROOT", root)   # numstats digests stay in the test root
    git(repo, "checkout", "-qb", "lane/part-swarm")
    for name in ("first", "second"):
        (repo / name).write_text(name)
        git(repo, "add", name)
        git(repo, "commit", "-qm", name)
    git(repo, "checkout", "-q", "main")
    git(repo, "cherry-pick", "lane/part-swarm~1")   # only half of it reached main
    git(repo, "update-ref", "refs/archive/lane/part-swarm", "lane/part-swarm")
    git(repo, "branch", "-qD", "lane/part-swarm")
    _brief(root, "done", "part", repo)
    (root / "dropped.tsv").write_text("lane/part-swarm\trejected: leftover\t\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    assert [r["class"] for r in classify_dropped(root, cache={})] == ["LOST"]


def _redo_env(o, root, monkeypatch):
    adds = []
    def add(*a):
        adds.append(a[3])
        (root / "queue" / f"{a[3]}.md").write_text(open(a[1]).read())
        return 0, "queued"
    monkeypatch.setattr(o, "ROOT", root)
    monkeypatch.setattr(o, "DRY", False)
    monkeypatch.setattr(o, "swarm", add)
    monkeypatch.setattr(o, "post", lambda *a, **k: True)
    monkeypatch.setattr(o.recipient, "resolve", lambda *a, **k: "asker")
    return adds


def test_five_lost_branch_rows_with_the_same_redo_base_queue_one(swarm_stack, tmp_path, monkeypatch):
    root, repo = _root(swarm_stack, tmp_path)
    from swarm import ops_loop as o
    _brief(root, "done", "fx-763-settings-1225", repo)
    (root / "dropped.tsv").write_text("".join(
        f"lane/fx-763-settings-1225-{s}-swarm\trejected: tests failed\t\n" for s in ("fix", "land", "rs", "swarm", "train")))
    adds = _redo_env(o, root, monkeypatch)
    o.drops_neverland({}, time.time())
    assert adds == ["fx-763-settings-1225-again"]
    # a new row from a later audit run queues no other redo of that base
    with open(root / "dropped.tsv", "a") as fh:
        fh.write("lane/fx-763-settings-1225-retry-swarm\trejected: tests failed\t\n")
    o.drops_neverland({}, time.time() + 60)
    assert adds == ["fx-763-settings-1225-again"]


def test_reason_named_replacement_active_blocks_redo_and_failed_replacement_allows_it(swarm_stack, tmp_path, monkeypatch):
    root, repo = _root(swarm_stack, tmp_path)
    from swarm import ops_loop as o
    _brief(root, "done", "fx-763-settings-1225", repo)
    _brief(root, "done", "fx-763b-settings-1225", repo)
    (root / "dropped.tsv").write_text("lane/fx-763-settings-1225-swarm\trejected: tests failed (only fx-763b-settings-1225 lands)\t\n")
    (root / "STATUS.tsv").write_text("2026-12-25T04:40Z\tplain\tfx-763b-settings-1225\tok\tcommits=1\n")
    adds = _redo_env(o, root, monkeypatch)
    o.drops_neverland({}, time.time())
    assert adds == []

    (root / "STATUS.tsv").write_text("2026-12-25T04:40Z\tplain\tfx-763b-settings-1225\tfail rc=1\tboom\n")
    o.drops_neverland({}, time.time() + 60)
    assert adds == ["fx-763-settings-1225-again"]


def test_replacement_in_queue_or_merged_briefs_blocks_redo(swarm_stack, tmp_path, monkeypatch):
    root, repo = _root(swarm_stack, tmp_path)
    from swarm import ops_loop as o
    _brief(root, "done", "fx-763-settings-1225", repo)
    _brief(root, "queue", "fx-763b-settings-1225", repo)
    (root / "dropped.tsv").write_text("lane/fx-763-settings-1225-swarm\trejected: tests failed (only fx-763b-settings-1225 lands)\t\n")
    adds = _redo_env(o, root, monkeypatch)
    o.drops_neverland({}, time.time())
    assert adds == []
    (root / "queue-merged").mkdir()
    (root / "queue" / "fx-763b-settings-1225.md").rename(root / "queue-merged" / "fx-763b-settings-1225.md")
    o.drops_neverland({}, time.time() + 60)
    assert adds == []


@pytest.mark.parametrize("reason,other,state,redo", [
    ("wrong per rv-fx-foo-1225", "rv-fx-foo-1225", "reviewed", True),            # its reviewer
    ("incomplete: conflicts with fx-bar-1225", "fx-bar-1225", "ok", True),        # a neighbour, not a replacement
    ("wrong, only fx-foob-1225 lands", "fx-foob-1225", "ok", False),
    ("wrong, replaced by fx-foob-1225.", "fx-foob-1225", "start", False),
    ("wrong, only fx-foob-1225 lands", "fx-foob-1225", "noop", True),             # the replacement made nothing
    ("wrong, only fx-foob-1225 lands", "fx-foob-1225", "stalled-15min-no-output", True),
    ("wrong, only fx-foob-1225 lands", "fx-foob-1225", "fail rc=1", True),
])
def test_only_a_named_replacement_that_can_still_land_blocks_the_redo(swarm_stack, tmp_path, monkeypatch, reason, other, state, redo):
    root, repo = _root(swarm_stack, tmp_path)
    from swarm import ops_loop as o
    _brief(root, "done", "fx-foo-1225", repo)
    _brief(root, "done", other, repo)
    (root / "dropped.tsv").write_text(f"lane/fx-foo-1225-swarm\trejected:{reason}\t\n")
    (root / "STATUS.tsv").write_text(f"2026-12-25T04:40Z\tplain\t{other}\t{state}\tx\n")
    adds = _redo_env(o, root, monkeypatch)
    o.drops_neverland({}, time.time())
    assert adds == (["fx-foo-1225-again"] if redo else [])


@pytest.mark.parametrize("reason,cls", [
    ("superseded: landed on main via its port or merge, checked at ba27fce608", "replaced-landed"),
    ("superseded: fewest-behind-main-first ordering on main: src/swarm/core/landing/train.py:243-249", "replaced-landed"),
    ("superseded: Main keeps the behaviour without the refactor: reviews.brief_review searches suffixes", "replaced-landed"),
    ("rejected: owner: paired readings were reworked in games/readings.js, nothing to land", "closed"),
    ("drop: adds only the asks-open.new script; its reviews already ruled drop", "closed"),
    ("drop: only adds a root asks-open.new data file and no code or test; not landable", "closed"),
    ("rejected: result recorded, do not use; branch kept", "closed"),
    ("rejected:rv-hunt-kimi-sample-repo-t123005 verdict drop", "closed"),
    ("rejected:hamster-rv-hunt-example-123 verdict drop", "closed"),
])
def test_a_terminal_closeout_reason_is_not_requeued_as_lost(swarm_stack, tmp_path, monkeypatch, reason, cls):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "fx-closeout-1229", repo)
    (root / "dropped.tsv").write_text(f"lane/fx-closeout-1229-swarm\t{reason}\t\n")
    from swarm import ops_loop as o
    from swarm.core.dropped import classify_dropped
    rows = classify_dropped(root, cache={})
    assert [r["class"] for r in rows] == [cls]
    adds = _redo_env(o, root, monkeypatch)
    o.drops_neverland({}, time.time())
    assert adds == []


def test_a_reviewed_replacement_commit_on_main_closes_the_weaker_drop(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "fx-ledger-incr-1228", repo)
    sha = git(repo, "rev-parse", "HEAD").strip()
    reason = f"drop: earlier weaker append-only version replaced by the reviewed fx-ledger-fix-1228 ({sha[:10]}) which fixes the same bug"
    (root / "dropped.tsv").write_text(f"lane/fx-ledger-incr-1228-swarm\t{reason}\t\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    rows = classify_dropped(root, cache={})
    assert [(r["class"], r["detail"]) for r in rows] == [("replaced-landed", f"replacement {sha[:10]} on main")]


def test_landed_via_commits_sha_on_main_closes_a_closeout_drop(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "fx-fx974-report-summary-1226", repo)
    sha = git(repo, "rev-parse", "HEAD").strip()
    reason = f"superseded: root lever_974.py has all of it; landed via commits {sha[:10]} and feedbeef00, with tests"
    (root / "dropped.tsv").write_text(f"lane/fx-fx974-report-summary-1226-swarm\t{reason}\t\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    rows = classify_dropped(root, cache={})
    assert [(r["class"], r["detail"]) for r in rows] == [("replaced-landed", f"replacement {sha[:10]} on main")]


def test_a_negated_on_main_claim_still_counts_as_lost(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "fx-closeout-1229", repo)
    (root / "dropped.tsv").write_text("lane/fx-closeout-1229-swarm\trejected: not on main; the port is still missing\t\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    rows = classify_dropped(root, cache={})
    assert rows[0]["class"] == "LOST"


def test_a_test_failure_on_main_does_not_count_as_the_work_landed(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "fx-closeout-1229", repo)
    (root / "dropped.tsv").write_text("lane/fx-closeout-1229-swarm\trejected: tests fail on main even before the branch\t\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    rows = classify_dropped(root, cache={})
    assert rows[0]["class"] == "LOST"


@pytest.mark.parametrize("reason,cls", [
    ("superseded: its port merged to master", "replaced-landed"),
    ("rejected: fixed upstream on main, nothing left", "replaced-landed"),
    ("rejected: already landed elsewhere on main", "replaced-landed"),
    ("drop: duplicate of landed work on main", "replaced-landed"),
    ("superseded: main got it in abc1234", "replaced-landed"),
    ("rejected: covered by its port on main", "replaced-landed"),
    ("rejected: ported already, on main", "replaced-landed"),
    ("drop: redo unnecessary: on main", "replaced-landed"),
    ("rejected: fix cannot be merged on main yet", "LOST"),
    ("rejected: merged never on main", "LOST"),
    ("rejected: branch not merged to master", "LOST"),
    ("rejected: nothing merged to master", "LOST"),
    ("rejected: no work landed upstream on main", "LOST"),
    ("rejected: nothing is carried already into main", "LOST"),
])
def test_an_on_main_claim_with_words_between_still_closes_and_negations_do_not(swarm_stack, tmp_path, reason, cls):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "fx-closeout-1229", repo)
    (root / "dropped.tsv").write_text(f"lane/fx-closeout-1229-swarm\t{reason}\t\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    rows = classify_dropped(root, cache={})
    assert rows[0]["class"] == cls


def test_one_dropped_job_is_counted_once():
    from swarm.core import dropped
    rows = [{"class": "LOST", "branch": "lane/a-swarm", "brief": "a"}, {"class": "LOST", "branch": "lane/a-swarm"}, {"class": "LOST", "branch": "lane/b-swarm"}]
    assert dropped.dropped_counts(rows)["LOST"] == 2

def test_dropped_counts_ignores_retry_cont_and_b_variants():
    from swarm.core import dropped
    rows = [{"class": "LOST", "branch": "lane/fx-foo-1225-swarm"},
            {"class": "LOST", "branch": "lane/fx-foo-1225-retry-swarm"},
            {"class": "LOST", "branch": "lane/fx-foo-1225-cont-swarm"},
            {"class": "LOST", "branch": "lane/fx-foo-1225b-swarm"},
            {"class": "LOST", "branch": "lane/fx-foo-1225-b-swarm"},
            {"class": "LOST", "branch": "lane/fx-bar-1225-swarm"}]
    assert dropped.dropped_counts(rows)["LOST"] == 2


def test_dropped_counts_keeps_a_review_as_its_own_job():
    from swarm.core import dropped
    rows = [{"class": "LOST", "branch": "lane/fx-foo-1225-swarm"},
            {"class": "LOST", "branch": "lane/rv-fx-foo-1225-swarm"}]
    assert dropped.dropped_counts(rows)["LOST"] == 2


def test_read_dropped_keeps_newest_swarm_row_and_indexes_briefs(tmp_path):
    from swarm.core import dropped
    (tmp_path / "dropped.tsv").write_text(
        "# comment\n\n"
        "lane/a-swarm\trejected: old\t\n"
        "lane/a-swarm\trejected: new\ta-again\n"
        "lane/b-train\trejected: other\tb-again\n")
    parsed, byraw = dropped._read_dropped(tmp_path)
    assert [(r["brief"], r["reason"]) for r in parsed] == [("a", "rejected: new"), ("b", "rejected: other")]
    assert byraw["a"]["reason"] == "rejected: new" and byraw["b"]["successor"] == "b-again"


def test_read_dropped_maps_fix_and_land_artifact_rows_to_the_base_job(tmp_path):
    from swarm.core import dropped
    (tmp_path / "dropped.tsv").write_text(
        "lane/job-fix\tsuperseded-by:replacement\treplacement\n"
        "lane/job-land\tsuperseded-by:replacement\treplacement\n"
        "lane/job-swarm\tsuperseded-by:replacement\treplacement\n")
    parsed, byraw = dropped._read_dropped(tmp_path)
    assert [r["brief"] for r in parsed] == ["job", "job", "job"]
    assert byraw["job"]["branch"] == "lane/job-swarm"


def test_collision_letter_reviews_join_their_base_target_family():
    from swarm.core import dropped
    idx = dropped._index({
        "rv-example-project-20261230",
        "rv-example-project-20261230c",
        "rv-example-project-20261230c-retry",
        "res-example-project-20261230c",
        "rv-merged-sw-other-project-80307f",
    })
    fam = dropped._family(idx, "example-project-20261230")
    assert "rv-example-project-20261230c" in fam
    assert "rv-example-project-20261230c-retry" in fam
    assert "res-example-project-20261230c" in fam
    assert "rv-merged-sw-other-project-80307f" not in dropped._family(idx, "merged-sw-other-project-80307")


def test_status_summary_and_drop_events_split_status_rows():
    from swarm.core import dropped
    events = [
        {"row": ["t", "plain", "a", "ok", "detail"], "time": 5, "ordinal": 1},
        {"row": ["t", "plain", "b", "dropped", "rejected: x", "by=ah_k"], "time": 7, "ordinal": 2},
        {"row": ["t", "plain", "-", "ok"], "time": 9, "ordinal": 3},
    ]
    last, oks = dropped._status_summary(events)
    assert last == {"a": ("ok", "detail", 5), "b": ("dropped", "rejected: x\tby=ah_k", 7)}
    assert oks == {"a"}
    assert dropped._drop_events(events) == {"b": ("rejected: x\tby=ah_k", 7)}


def test_branches_for_adds_lane_variants_and_brief_lane_branches():
    from swarm.core import dropped
    mrecs = [
        {"header": {"branch": "lane/foo-swarm"}, "text": ""},
        {"header": {}, "text": "branch lane/bar-train", "branch": "lane/bar-train"},
    ]
    got = dropped._branches_for("rv-foo", mrecs)
    assert got[:6] == [
        "lane/rv-foo-swarm", "lane/rv-foo-train", "lane/rv-foo-rs",
        "lane/foo-swarm", "lane/foo-train", "lane/foo-rs",
    ]
    assert "lane/bar-train" in got and len(got) == len(set(got))


def test_queue_known_reads_briefs_status_dropped_folded_and_tips():
    from types import SimpleNamespace
    from swarm.core import dropped
    ctx = SimpleNamespace(
        briefs={"inbrief": {}}, last={"instatus": None}, byraw={"indrop": {}},
        folded={"infold": "x"}, all_tips={"lane/intip-swarm"},
        lp=SimpleNamespace(ARCHIVE_REF="refs/archive/"),
    )
    assert all(dropped._queue_known(k, ctx) for k in ("inbrief", "instatus", "indrop", "infold", "intip"))
    assert not dropped._queue_known("missing", ctx)


def test_prune_cache_keeps_only_current_snapshot_keys():
    from swarm.core import dropped
    snaps = {"repo": ("main", "msha", {"lane/a-swarm": "tip"}, set())}
    cache = {"repo\0lane/a-swarm\0tip\0msha": True, "repo\0lane/a-swarm\0tip\0msha\0same": True, "repo\0lane/gone\0tip\0msha": True}
    dropped._prune_cache(cache, snaps)
    assert set(cache) == {"repo\0lane/a-swarm\0tip\0msha", "repo\0lane/a-swarm\0tip\0msha\0same"}


def test_rejected_by_asker_matches_only_its_own_drop_event():
    from types import SimpleNamespace
    from swarm.core import dropped
    dr = SimpleNamespace(owner_part=lambda x: x)
    src = {"header": {"by": "ah_desk-1"}}
    event = {"a": ("rejected: bad\tby=ah_desk-1\tother", 1)}
    assert dropped._rejected_by_asker(dr, src, "rejected: bad", "a", event)
    assert not dropped._rejected_by_asker(dr, src, "rejected: bad", "a", {"a": ("rejected: bad\tby=ah_other", 1)})
    assert not dropped._rejected_by_asker(dr, None, "rejected: bad", "a", event)


def test_one_dropped_job_with_fix_land_and_retry_rows_is_counted_once():
    from swarm.core import dropped
    rows = [{"class": "LOST", "branch": b} for b in (
        "lane/fx-763-settings-1225-swarm", "lane/fx-763-settings-1225-fix",
        "lane/fx-763-settings-1225-land", "lane/fx-763-settings-1225-rs",
        "lane/fx-763-settings-1225-train", "lane/fx-763-settings-1225-again-swarm")]
    rows.append({"class": "LOST", "branch": "lane/fx-763b-settings-1225-swarm"})
    assert dropped.dropped_counts(rows)["LOST"] == 2


def test_swarm_drop_accepts_plain_words_as_operator_reason(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    for tid, why, want in (
        ("p1", "too old, replace it", "operator: too old, replace it"),
        ("p2", "operator: keep this text", "operator: keep this text"),
        ("p3", "operator asked to stop", "operator: operator asked to stop"),
    ):
        _brief(root, "queue", tid, repo)
        r = subprocess.run([sys.executable, str(REPO / "swarm"), "drop", tid, "--why", why],
                           capture_output=True, text=True, env=dict(os.environ))
        assert r.returncode == 0, r.stderr
        assert (root / "done" / f"{tid}.md").exists()
        assert f"lane/{tid}-swarm\t{want}" in (root / "dropped.tsv").read_text()


def test_a_drop_superseded_by_work_outside_the_queue_is_closed_not_lost(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "old", repo)
    _brief(root, "done", "chain", repo)
    (root / "dropped.tsv").write_text(
        "lane/old-swarm\tsuperseded-by:outside-work\toutside-work\n"
        "lane/chain-swarm\tsuperseded-by:mid\tmid\n"
        "lane/mid-swarm\tsuperseded-by:outside-two\toutside-two\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped, dropped_counts
    rows = classify_dropped(root, cache={})
    got = {r["brief"]: (r["class"], r["detail"]) for r in rows}
    assert got == {
        "old": ("closed", "successor outside-work is not a queue job"),
        "chain": ("closed", "successor outside-two is not a queue job"),
        "mid": ("closed", "successor outside-two is not a queue job"),
    }
    assert dropped_counts(rows)["LOST"] == 0


def test_a_collision_letter_retry_of_the_replacement_review_keeps_the_drop_waiting(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    for tid in ("old", "chain"):
        _brief(root, "done", tid, repo)
    for tid in ("rv-combined-20261230", "rv-combined-20261230c", "res-combined-20261230c", "rv-land-combine-20261230"):
        _brief(root, "done", tid, repo)
    git(repo, "checkout", "-qb", "lane/combined-20261230-swarm")
    (repo / "replacement").write_text("replacement")
    git(repo, "add", "replacement")
    git(repo, "commit", "-qm", "replacement")
    git(repo, "checkout", "-q", "main")
    (root / "STATUS.tsv").write_text(
        f"2026-12-30T23:39Z\tplain\trv-combined-20261230\tstopped\tcancelled\n"
        f"2026-12-30T23:40Z\tplain\trv-land-combine-20261230\tdropped\tsuperseded-by:lane/combined-20261230-swarm\n"
        f"2026-12-31T02:30Z\tplain\tres-combined-20261230c\tok\tcommits=1 sha=abc123\n")
    (root / "dropped.tsv").write_text(
        "lane/old-swarm\tsuperseded-by:lane/combined-20261230-swarm\tlane/combined-20261230-swarm\n"
        "lane/chain-swarm\tsuperseded-by:lane/land-combine-20261230\tlane/land-combine-20261230\n"
        "lane/rv-land-combine-20261230-swarm\tsuperseded-by:lane/combined-20261230-swarm\tlane/combined-20261230-swarm\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core.dropped import classify_dropped
    rows = classify_dropped(root, cache={})
    assert [(r["brief"], r["class"]) for r in rows] == [("old", "replaced-waiting"), ("chain", "replaced-waiting"), ("rv-land-combine-20261230", "replaced-waiting")], rows
    assert all(r["detail"].startswith(("successor", "review job")) for r in rows), rows


def test_classify_dropped_scans_each_branch_landed_state_once_per_pass(swarm_stack, tmp_path, monkeypatch):
    root, repo = _root(swarm_stack, tmp_path)
    for tid in ("s", "a", "b", "c"):
        _brief(root, "done", tid, repo)
    git(repo, "checkout", "-qb", "lane/s-swarm")
    (repo / "s").write_text("s")
    git(repo, "add", "s"); git(repo, "commit", "-qm", "s")
    git(repo, "checkout", "-q", "main")
    (root / "STATUS.tsv").write_text(time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()) + "\tplain\ts\tok\tdone\n")
    (root / "dropped.tsv").write_text("".join(f"lane/{x}-swarm\tsuperseded-by:s\ts\n" for x in ("a", "b", "c")))
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core import dropped
    calls = {}
    orig = dropped._landed_scan

    def counted(br, snaps, cache, root):
        calls[br] = calls.get(br, 0) + 1
        return orig(br, snaps, cache, root)

    monkeypatch.setattr(dropped, "_landed_scan", counted)
    rows = dropped.classify_dropped(root, now=time.time(), cache={})
    assert len(rows) == 3 and all(r["class"] == "replaced-waiting" for r in rows)
    assert calls.get("lane/s-swarm") == 1 and max(calls.values()) == 1, calls


def test_chain_ids_uses_bisect_over_sorted_keys_not_a_full_scan(monkeypatch):
    from types import SimpleNamespace
    from swarm.core import dropped
    keys = sorted(["job", "job-cont", "job-retry", "job-rq", "job-related", "other"])
    left, right = [], []
    ol, or_ = dropped.bisect.bisect_left, dropped.bisect.bisect_right
    monkeypatch.setattr(dropped.bisect, "bisect_left", lambda arr, x: (left.append(x), ol(arr, x))[1])
    monkeypatch.setattr(dropped.bisect, "bisect_right", lambda arr, x: (right.append(x), or_(arr, x))[1])
    ctx = SimpleNamespace(last_keys=keys)   # no ctx.last: a scan over its keys would fail
    assert dropped._chain_ids(ctx, "job") == ["job-cont", "job-retry", "job-rq"]
    assert left == ["job"] and right == ["job\uffff"]


def test_equal_status_timestamps_pick_the_successor_written_first_like_main(swarm_stack, tmp_path):
    root, repo = _root(swarm_stack, tmp_path)
    _brief(root, "done", "old", repo)
    git(repo, "checkout", "-qb", "lane/job-cont-swarm")
    (repo / "cont").write_text("cont")
    git(repo, "add", "cont"); git(repo, "commit", "-qm", "cont")
    git(repo, "checkout", "-q", "main")
    ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    (root / "STATUS.tsv").write_text(
        f"{ts}\tplain\tjob\tdropped\trejected: tests failed\t\n"
        f"{ts}\tplain\tjob-retry\tdropped\toperator: stop\t\n"
        f"{ts}\tplain\tjob-cont\tok\tdone\n")
    (root / "dropped.tsv").write_text("lane/old-swarm\tsuperseded-by:job\tjob\n")
    from swarm import ops_loop  # noqa: F401 (wires the drop audit)
    from swarm.core import dropped
    rows = dropped.classify_dropped(root, now=time.time(), cache={})
    assert [(r["class"], r["detail"]) for r in rows] == [("operator", "successor job-retry closed (operator: stop)")], rows


def test_drops_requeue_can_take_one_id_at_a_time(monkeypatch):
    import argparse, types
    from swarm import cli
    seen = []
    audit = types.SimpleNamespace(
        classify_dropped=lambda root, days=7, cache=None: [],
        scan=lambda root, days: [{"brief": "a", "job": "a-job"}, {"brief": "b", "job": "b-job"}],
        requeue_needs=lambda rows, root, dry=True: seen.extend(r["brief"] for r in rows) or [],
        render_dropped=lambda rows, all_rows=False, actions=None: "",
        action_lines=lambda res: [])
    monkeypatch.setattr(cli, "_ops", lambda: types.SimpleNamespace(drops_audit=audit))
    monkeypatch.setattr(cli, "_landing_state", types.SimpleNamespace(json_read=lambda p, d: {}))
    cli.cmd_drops(argparse.Namespace(days=7, requeue=True, dry_run=True, all=False, id="b"))
    assert seen == ["b"], seen


def test_requeue_rebuilds_a_review_brief_whose_work_cwd_is_gone_from_its_repo_header(swarm_stack, tmp_path):
    from swarm import ops_loop  # noqa: F401  (wires the requeue hooks)
    from swarm.core import requeue as rq
    st = swarm_stack({"laneA": lane(), "laneB": lane()})
    repo = mkrepo(tmp_path / "repo")
    git(repo, "branch", "lane/tgt-swarm")
    (st.root / "queue-rejected").mkdir(exist_ok=True)
    (st.root / "queue-rejected" / "rv-tgt.md").write_text(
        f"cwd: {tmp_path}/work/rv-tgt\nlane: laneA\nrepo: {repo}\nReview the branch lane/tgt-swarm.\n")
    conf = {"lanes": {"laneA": {"cap": 2}, "laneB": {"cap": 2}}, "kinds": {"build": ["laneA", "laneB"]}}
    row = {"brief": "rv-tgt", "job": "rv-tgt", "lane": "laneA", "class": "bounced", "disposition": "needs-requeue"}
    out = rq.requeue_needs([row], root=st.root, conf=conf, dry=True)
    assert out and out[0][1] in ("dry", "queued"), out
