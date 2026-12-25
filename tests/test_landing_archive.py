"""Archive sweep: a lane branch leaves refs/heads only when nothing can be lost by it."""
import fcntl
import time

from conftest import git, lane, mkrepo
from swarm.core import task as task_store
from swarm.core.landing import archive as A, proof


def _swarm(swarm_stack):
    """A temp swarm that is its own repo, as the sweep sees one."""
    st = swarm_stack({"plain": lane()})
    return mkrepo(st.root)


def _job(root, tid, state="ok", merge=True, commit=True):
    name = f"lane/{tid}-swarm"
    git(root, "checkout", "-q", "-b", name, "main")
    if commit:
        (root / f"{tid}.txt").write_text(tid)
        git(root, "add", f"{tid}.txt")
        git(root, "commit", "-qm", tid)
    git(root, "checkout", "-q", "main")
    if merge and commit:
        git(root, "merge", "-q", "--no-ff", "-m", f"land {tid}", name)
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write(f"2026-01-01T00:00Z\tplain\t{tid}\t{state}\t\n")
    return git(root, "rev-parse", name).strip()


def _ref(root, name):
    return git(root, "rev-parse", "-q", "--verify", name, check=False).strip()


def test_sweep_keeps_unsaved_named_unproven_and_running_work(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "done")
    _job(root, "dirty")
    git(root, "worktree", "add", "-q", str(root / "work" / "dirty"), "lane/dirty-swarm")
    (root / "work" / "dirty" / "wip.txt").write_text("unsaved\n")
    _job(root, "named")
    (root / "queue" / "next.md").write_text(f"cwd: {root}\nlane: any\ncheck lane/named-swarm\n")
    _job(root, "unlanded", state="fail rc=1", merge=False)
    _job(root, "running", state="start", commit=False)
    A.sweep(root, R={})
    heads = git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/lane/").split()
    assert sorted(heads) == [f"lane/{t}-swarm" for t in ("dirty", "named", "running", "unlanded")]
    assert (root / "work" / "dirty" / "wip.txt").exists() and _ref(root, "refs/archive/lane/done-swarm")


def test_a_branch_that_moved_after_the_plan_stays(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "mv")
    items = A.plan(root, str(root))[0]
    assert [i["name"] for i in items] == ["lane/mv-swarm"]
    git(root, "checkout", "-q", "lane/mv-swarm")
    (root / "late.txt").write_text("x")
    git(root, "add", "late.txt")
    git(root, "commit", "-qm", "late")
    git(root, "checkout", "-q", "main")
    moved, _ = A.apply(root, str(root), items)
    assert not moved and _ref(root, "lane/mv-swarm")


def test_a_reused_lane_name_overwrites_no_archive_and_is_not_landed(swarm_stack):
    root = _swarm(swarm_stack)
    old = _job(root, "re")
    A.sweep(root, R={})
    assert "lane/re-swarm" in proof.archived_landed(root)
    git(root, "rm", "-q", "re.txt")
    git(root, "commit", "-qm", "remove")
    new = _job(root, "re", merge=False)
    assert "lane/re-swarm" not in proof.archived_landed(root)
    git(root, "merge", "-q", "--no-ff", "-m", "land again", "lane/re-swarm")
    A.sweep(root, R={})
    assert _ref(root, "refs/archive/lane/re-swarm") == old
    assert _ref(root, f"refs/archive/lane/re-swarm-{new[:12]}") == new


def test_cap_defers_overflow_and_keep_protects(swarm_stack):
    root = _swarm(swarm_stack)
    for tid in ("a", "b", "kept"):
        _job(root, tid)
    res = A.sweep(root, R={"archive": {"cap": 1, "keep": ["kept"]}})
    assert len(res["moved"]) == 1 and len(res["deferred"]) == 1
    assert res["skips"]["protected"] == 1 and _ref(root, "lane/kept-swarm")


def test_sweep_records_ledger_and_archives_task(swarm_stack):
    root = _swarm(swarm_stack)
    db = root / "telemetry.db"
    task_store.open_task(db, "rec", project="repo")
    sha = _job(root, "rec")
    A.sweep(root, R={})
    ledger = (root / proof.LEDGER).read_text()
    assert f"lane/rec-swarm\t{sha}\trefs/archive/lane/rec-swarm\t" in ledger
    con = task_store.connect(db, ro=True)
    try:
        row = con.execute("SELECT state, step FROM task WHERE id='rec'").fetchone()
    finally:
        con.close()
    assert row == ("archived", "archived")


def test_sweep_respects_exclusive_archive_lock(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "lk")
    with open(root / ".archive.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = A.sweep(root, R={})
    assert not res["moved"] and res["skips"]["sweep-running"] == 1
    assert _ref(root, "lane/lk-swarm")


def test_dry_run_plans_without_moving_or_writing(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "dr")
    res = A.sweep(root, dry=True, R={})
    assert [i["name"] for i in res["items"]] == ["lane/dr-swarm"] and not res["moved"]
    assert _ref(root, "lane/dr-swarm") and not _ref(root, "refs/archive/lane/dr-swarm")
    assert not (root / proof.LEDGER).exists() and not (root / "ARCHIVE.log").exists()


def test_backlog_counts_repo_and_kind_with_a_daily_history(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    for b in ("lane/rv-a-swarm", "lane/res-b-swarm", "lane/land-c-swarm", "lane/plain-d-swarm"):
        git(repo, "checkout", "-q", "-b", b, "main")
        (repo / "x.txt").write_text(b)
        git(repo, "add", "x.txt")
        git(repo, "commit", "-qm", b)
        git(repo, "checkout", "-q", "main")
    now = time.time()
    b = A.backlog(repo, now=now, R={})
    assert (b["unmerged"], b["by_kind"]) == (4, {"review": 1, "resolver": 1, "landing": 1, "build": 1})
    assert b["by_repo"] == {repo.name: 4}
    daily = A.backlog_daily(repo, now=now, R={})
    assert daily == {repo.name: {"today": 4, "yesterday": None, "change": None}}
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    assert (repo / "BACKLOG_DAILY.tsv").read_text().splitlines() == [f"{day}\t{repo.name}\t4"]
    later = now + 86400
    git(repo, "checkout", "-q", "-b", "lane/rv-e-swarm", "main")
    (repo / "y.txt").write_text("e")
    git(repo, "add", "y.txt")
    git(repo, "commit", "-qm", "e")
    git(repo, "checkout", "-q", "main")
    d2 = A.backlog_daily(repo, now=later, R={})
    assert d2[repo.name] == {"today": 5, "yesterday": 4, "change": 1}
    assert A.backlog_rises(d2) == [(repo.name, 5, 4, 1)]
    assert A.backlog_rises(A.backlog_daily(repo, now=later + 86400, R={})) == []
