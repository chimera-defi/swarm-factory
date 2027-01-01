"""Archive sweep: a lane branch leaves refs/heads only when nothing can be lost by it."""
import fcntl
import os
import json
import time

from conftest import git, lane, mkrepo
from swarm.core import settings, task as task_store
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


def test_sweep_retires_an_empty_finished_branch(swarm_stack):
    root = _swarm(swarm_stack)
    git(root, "checkout", "-q", "-b", "lane/empty-swarm", "main")
    git(root, "commit", "-q", "--allow-empty", "-m", "empty")
    git(root, "checkout", "-q", "main")
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write("2026-01-01T00:00Z\tplain\tempty\tok\t\n")

    items, skips = A.plan(root, str(root))

    assert [i["name"] for i in items] == ["lane/empty-swarm"], skips
    assert items[0]["how"] == "empty, no code" and not items[0]["landing"]


def test_a_ledger_edit_is_not_report_only(tmp_path, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "archive.ledger_files", (["LEDGER.md"], ""))
    assert A._report_only(tmp_path, "example", ["reports/x.md", "NOTES.md"])
    assert not A._report_only(tmp_path, "example", ["LEDGER.md"])


def test_a_selfcheck_due_row_is_not_archived_as_report_only(swarm_stack):
    root = _swarm(swarm_stack)
    git(root, "checkout", "-q", "-b", "lane/selfcheck-6-1223-swarm", "main")
    (root / "DUE.tsv").write_text("*\toperator\trule-6\tshell check\n")
    git(root, "add", "DUE.tsv")
    git(root, "commit", "-qm", "rule-6 check")
    git(root, "checkout", "-q", "main")
    _status(root, "selfcheck-6-1223")

    items, skips = A.plan(root, str(root))

    assert items == [] and skips["unproven"] == 1, (items, dict(skips))
    A.sweep(root, R={})
    assert _ref(root, "lane/selfcheck-6-1223-swarm")
    assert not _archived(root, "lane/selfcheck-6-1223-swarm")


def test_a_git_diff_error_does_not_archive_an_unmerged_branch(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    _job(root, "giterr", merge=False)
    real = A._git
    def fake(repo, *a):
        if "diff" in a: return None
        return real(repo, *a)
    monkeypatch.setattr(A, "_git", fake)
    items, skips = A.plan(root, str(root))
    assert items == [] and skips["git-error"] == 1, (items, dict(skips))
    assert not _archived(root, "lane/giterr-swarm")
    A.sweep(root, R={})
    assert _ref(root, "lane/giterr-swarm") and not _archived(root, "lane/giterr-swarm")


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


def test_a_dropped_row_with_an_empty_reason_still_retires_the_branch(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "dr0", merge=False)
    (root / "dropped.tsv").write_text("lane/dr0-swarm\t\t\n")
    items, skips = A.plan(root, str(root))
    assert [i["name"] for i in items] == ["lane/dr0-swarm"], (items, dict(skips))
    assert items[0]["how"] == "dropped" and not items[0]["landing"]


def test_an_empty_reason_drop_row_counts_as_dropped_for_finish_and_backlog(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "drf", merge=False)
    sha_a = _job(root, "dra", merge=False)
    (root / "dropped.tsv").write_text("lane/drf-swarm\t\t\nlane/dra-swarm\t\t\n")
    A.finish_branches(root, {"id": "drf", "cwd": str(root), "tree": (), "opts": {}, "box_refs": []})
    assert "lane/drf-swarm\t" in (root / proof.LEDGER).read_text() and "\tdropped\t" in (root / proof.LEDGER).read_text()
    git(root, "update-ref", "-d", "refs/heads/lane/drf-swarm")
    git(root, "update-ref", "refs/archive/lane/dra-swarm", sha_a)
    git(root, "update-ref", "-d", "refs/heads/lane/dra-swarm")
    b = A.backlog(root, now=time.time(), R={})
    assert b["unmerged"] == 0, b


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


def test_an_archive_with_no_reason_counts_as_unmerged(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    rows = []
    for b, reason in (("nr", ""), ("rr", "landed on main")):
        git(repo, "checkout", "-q", "-b", f"lane/{b}-swarm", "main")
        (repo / f"{b}.txt").write_text(b)
        git(repo, "add", f"{b}.txt")
        git(repo, "commit", "-qm", b)
        git(repo, "checkout", "-q", "main")
        sha = git(repo, "rev-parse", f"lane/{b}-swarm").strip()
        git(repo, "update-ref", "-m", "archive: test", f"refs/archive/lane/{b}-swarm", sha)
        git(repo, "update-ref", "-d", f"refs/heads/lane/{b}-swarm")
        if reason:
            rows.append("\t".join(("2026-12-25T00:00Z", proof.repo_key(repo), f"lane/{b}-swarm", sha,
                                   f"refs/archive/lane/{b}-swarm", reason, "", "-")) + "\n")
    (repo / proof.LEDGER).write_text("".join(rows))
    b = A.backlog(repo, now=time.time(), R={})
    assert b["unmerged"] == 1, b          # only the reasonless archive stays unmerged
    assert b["by_repo"] == {repo.name: 1} and b["by_kind"] == {"build": 1}, b


def test_an_archive_with_a_dropped_reason_is_not_unmerged(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/dr-swarm", "main")
    (repo / "dr.txt").write_text("dr")
    git(repo, "add", "dr.txt")
    git(repo, "commit", "-qm", "dr")
    git(repo, "checkout", "-q", "main")
    sha = git(repo, "rev-parse", "lane/dr-swarm").strip()
    git(repo, "update-ref", "-m", "archive: test", "refs/archive/lane/dr-swarm", sha)
    git(repo, "update-ref", "-d", "refs/heads/lane/dr-swarm")
    (repo / proof.LEDGER).write_text("")   # no ledger row for it
    (repo / "dropped.tsv").write_text("lane/dr-swarm\tsuperseded-by:other\t\n")
    b = A.backlog(repo, now=time.time(), R={})
    assert b["unmerged"] == 0, b          # the dropped.tsv reason counts as recorded
    assert b["by_repo"] == {repo.name: 0}, b


def test_a_train_copy_whose_source_landed_is_not_held_open(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "src")   # lane/src-swarm merged into main
    git(root, "checkout", "-q", "-b", "lane/src-train", "lane/src-swarm")
    (root / "copy.txt").write_text("copy\n")
    git(root, "add", "copy.txt")
    git(root, "commit", "-qm", "train copy")
    git(root, "checkout", "-q", "main")
    (root / "train.json").write_text(json.dumps({"branches": {"lane/src-train": {"state": "resolving"}}}))
    items, skips = A.plan(root, str(root))
    names = [i["name"] for i in items]
    assert "lane/src-train" in names, (names, dict(skips))
    assert skips["train-open"] == 0, dict(skips)


def test_per_repo_line_shows_today_yesterday_and_change():
    from swarm.addons.pulse import per_repo_line
    daily = {"b": {"today": 9, "yesterday": None, "change": None},
             "a": {"today": 5, "yesterday": 4, "change": 1},
             "c": {"today": 0, "yesterday": 0, "change": 0}}
    got = per_repo_line(daily)
    assert got == "b 9|-|-, a 5|4|+1", got


def _wire(monkeypatch):
    """Let mark_siblings write its supersede rows and move refs."""
    seen = []
    monkeypatch.setattr(A.history, "validate_why", lambda *a: (True, "", "", ""))
    monkeypatch.setattr(A.history, "append_dropped", lambda root, names, why, successor=None: seen.append((list(names), why)))
    return seen


def _branch(root, name, start, tag):
    git(root, "checkout", "-q", "-b", name, start)
    (root / f"{tag}.txt").write_text(tag)
    git(root, "add", f"{tag}.txt")
    git(root, "commit", "-qm", tag)
    git(root, "checkout", "-q", "main")


def _status(root, tid, state="ok"):
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write(f"2026-01-01T00:00Z\tplain\t{tid}\t{state}\t\n")


def _archived(root, name):
    return git(root, "rev-parse", "-q", "--verify", "refs/archive/" + name, check=False).strip()


def test_mark_siblings_closes_rv_and_rvb_copies_of_a_landed_target(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    seen = _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    git(root, "merge", "-q", "--no-ff", "-m", "land tgt", "lane/tgt-swarm")
    _status(root, "tgt")
    _branch(root, "lane/rv-tgt-swarm", "lane/tgt-swarm", "rv")
    _status(root, "rv-tgt")
    _branch(root, "lane/rvb-tgt-swarm", "lane/tgt-swarm", "rvb")
    _status(root, "rvb-tgt")
    (root / "reports").mkdir(exist_ok=True)
    (root / "reports" / "rv-tgt.md").write_text("verdict\n")
    (root / "reports" / "rvb-tgt.md").write_text("verdict\n")
    A.sweep(root, R={})
    assert _archived(root, "lane/rv-tgt-swarm") and _archived(root, "lane/rvb-tgt-swarm")
    assert [n for names, _ in seen for n in names] == ["lane/rv-tgt-swarm", "lane/rvb-tgt-swarm"]


def test_mark_siblings_keeps_a_review_copy_whose_verdict_is_not_saved(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    git(root, "merge", "-q", "--no-ff", "-m", "land tgt", "lane/tgt-swarm")
    _status(root, "tgt")
    _branch(root, "lane/rv-tgt-swarm", "lane/tgt-swarm", "rv")
    _status(root, "rv-tgt")
    A.sweep(root, R={})
    assert git(root, "rev-parse", "-q", "--verify", "lane/rv-tgt-swarm", check=False).strip()
    assert not _archived(root, "lane/rv-tgt-swarm")


def test_mark_siblings_skips_the_landing_proof_for_a_review_copy_it_keeps(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    git(root, "merge", "-q", "--no-ff", "-m", "land tgt", "lane/tgt-swarm")
    _status(root, "tgt")
    _branch(root, "lane/rv-tgt-swarm", "lane/tgt-swarm", "rv")
    _status(root, "rv-tgt")
    seen, real = [], A.lp.landed_proof
    def spy(repo, branch, main, **kw):
        seen.append(branch)
        return real(repo, branch, main, **kw)
    monkeypatch.setattr(A.lp, "landed_proof", spy)
    A.sweep(root, R={})
    assert "lane/rv-tgt-swarm" not in seen
    assert git(root, "rev-parse", "-q", "--verify", "lane/rv-tgt-swarm", check=False).strip()


def test_mark_siblings_closes_rb_and_res_copies_of_a_landed_target(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    seen = _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    repo = os.path.basename(str(root))
    _branch(root, f"lane/rb-{repo}-tgt-swarm", "lane/tgt-swarm", "rb")
    _branch(root, "lane/res-tgt-2-rs", "lane/tgt-swarm", "res")
    git(root, "checkout", "-q", "lane/tgt-swarm")
    git(root, "merge", "-q", "--no-ff", "-m", "rb", f"lane/rb-{repo}-tgt-swarm")
    git(root, "merge", "-q", "--no-ff", "-m", "res", "lane/res-tgt-2-rs")
    git(root, "checkout", "-q", "main")
    git(root, "merge", "-q", "--no-ff", "-m", "land tgt", "lane/tgt-swarm")
    _status(root, "tgt")
    _status(root, f"rb-{repo}-tgt")
    _status(root, "res-tgt-2")
    A.sweep(root, R={})
    assert _archived(root, f"lane/rb-{repo}-tgt-swarm") and _archived(root, "lane/res-tgt-2-rs")


def test_mark_siblings_keeps_an_ok_resolver_copy_with_unmerged_commits(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    git(root, "merge", "-q", "--no-ff", "-m", "land tgt", "lane/tgt-swarm")
    _status(root, "tgt")
    _branch(root, "lane/res-tgt-2-rs", "lane/tgt-swarm", "res")
    _status(root, "res-tgt-2")
    A.sweep(root, R={})
    assert _ref(root, "lane/res-tgt-2-rs") and not _archived(root, "lane/res-tgt-2-rs")


def test_mark_siblings_does_not_take_a_review_copy_by_family_or_chain_name(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    git(root, "merge", "-q", "--no-ff", "-m", "land tgt", "lane/tgt-swarm")
    _status(root, "tgt")
    _branch(root, "lane/hamster-rv-tgt-cont-swarm", "lane/tgt-swarm", "rv")
    _status(root, "hamster-rv-tgt-cont")
    (root / "reports").mkdir(exist_ok=True)
    (root / "reports" / "hamster-rv-tgt-cont.md").write_text("verdict\n")
    A.sweep(root, R={})
    assert _ref(root, "lane/hamster-rv-tgt-cont-swarm") and not _archived(root, "lane/hamster-rv-tgt-cont-swarm")


def test_mark_siblings_closes_a_train_copy_of_a_landed_target(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    seen = _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    git(root, "merge", "-q", "--no-ff", "-m", "land tgt", "lane/tgt-swarm")
    _status(root, "tgt")
    _branch(root, "lane/tgt-train", "lane/tgt-swarm", "train")
    (root / "train.json").write_text(json.dumps({"branches": {"lane/tgt-train": {"state": "empty"}}}))
    A.sweep(root, R={})
    assert _archived(root, "lane/tgt-train")
    assert any("lane/tgt-train" in names for names, _ in seen), seen


def test_mark_siblings_closes_rv_and_rvb_copies_of_a_dropped_target(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    seen = _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    _status(root, "tgt", state="dropped")
    (root / "dropped.tsv").write_text("lane/tgt-swarm\toperator: no work\t\n")
    _branch(root, "lane/rv-tgt-swarm", "lane/tgt-swarm", "rv")
    _status(root, "rv-tgt")
    _branch(root, "lane/rvb-tgt-swarm", "lane/tgt-swarm", "rvb")
    _status(root, "rvb-tgt")
    (root / "reports").mkdir(exist_ok=True)
    (root / "reports" / "rv-tgt.md").write_text("verdict\n")
    (root / "reports" / "rvb-tgt.md").write_text("verdict\n")
    A.sweep(root, R={})
    assert _archived(root, "lane/rv-tgt-swarm") and _archived(root, "lane/rvb-tgt-swarm")
    assert any("lane/rv-tgt-swarm" in names for names, _ in seen), seen


def test_mark_siblings_closes_rb_and_res_copies_of_a_dropped_target(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    seen = _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    _status(root, "tgt", state="dropped")
    (root / "dropped.tsv").write_text("lane/tgt-swarm\toperator: no work\t\n")
    repo = os.path.basename(str(root))
    _branch(root, f"lane/rb-{repo}-tgt-swarm", "lane/tgt-swarm", "rb")
    _status(root, f"rb-{repo}-tgt", state="dropped")
    _branch(root, "lane/res-tgt-2-rs", "lane/tgt-swarm", "res")
    _status(root, "res-tgt-2", state="dropped")
    A.sweep(root, R={})
    assert _archived(root, f"lane/rb-{repo}-tgt-swarm") and _archived(root, "lane/res-tgt-2-rs")


def test_mark_siblings_closes_a_train_copy_of_a_dropped_target(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    seen = _wire(monkeypatch)
    _branch(root, "lane/tgt-swarm", "main", "tgt")
    _status(root, "tgt", state="dropped")
    (root / "dropped.tsv").write_text("lane/tgt-swarm\toperator: no work\t\n")
    _branch(root, "lane/tgt-train", "lane/tgt-swarm", "train")
    (root / "train.json").write_text(json.dumps({"branches": {"lane/tgt-train": {"state": "empty"}}}))
    A.sweep(root, R={})
    assert _archived(root, "lane/tgt-train")
    assert any("lane/tgt-train" in names for names, _ in seen), seen


def test_package_reads_saved_verdict_without_archive_land(tmp_path):
    (tmp_path / "out").mkdir()
    for job in ("rv-example", "review-example"):
        (tmp_path / "out" / f"{job}.plain.log").write_text("VERDICT: land\n")
        assert A._verdict_saved(tmp_path, job)


def test_one_pass_reads_status_and_live_state_once(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    calls = {"rows": 0, "gather": 0}
    real_rows = A.history._advance
    def rows(*a, **k):
        calls["rows"] += 1
        return real_rows(*a, **k)
    def gather(root):
        calls["gather"] += 1
        return {"cwds": []}
    monkeypatch.setattr(A.history, "_advance", rows)
    monkeypatch.setattr(A, "_TIDY_GATHER", gather)

    with A._pass():
        A._status_maps(root); A._status_maps(root)
        A._live(root); A._live(root)

    assert calls == {"rows": 1, "gather": 1}


def test_fresh_status_checks_reuse_one_scan_while_STATUS_is_unchanged(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    _status(root, "done")
    calls = {"rows": 0}
    real_rows = A.history._advance
    def rows(*a, **k):
        calls["rows"] += 1
        return real_rows(*a, **k)
    monkeypatch.setattr(A.history, "_advance", rows)

    A._status_maps(root)
    with A._fresh():
        assert A._status_maps(root)[0].get("done") == "ok"
        assert A._status_maps(root)[0].get("done") == "ok"
    assert calls["rows"] == 1

    _status(root, "late")
    with A._fresh():
        assert A._status_maps(root)[0].get("late") == "ok"
    assert calls["rows"] == 2


def test_train_lock_busy_does_not_spend_the_cap_on_train_copies(swarm_stack):
    root = _swarm(swarm_stack)
    git(root, "checkout", "-q", "-b", "lane/a-train", "main")
    git(root, "commit", "-q", "--allow-empty", "-m", "train")
    git(root, "checkout", "-q", "main")
    _job(root, "b")
    with open(root / ".train.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = A.sweep(root, R={"archive": {"cap": 1}})
    assert res["moved"] == ["lane/b-swarm"], res
    assert res["skips"]["train-running"] >= 1 and _ref(root, "lane/a-train")
    assert _archived(root, "lane/b-swarm")


def test_sweep_covers_repos_found_by_tidy_not_only_the_archive_list(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    other = mkrepo(root.parent / "other")
    _job(other, "extra")
    _status(root, "extra")
    monkeypatch.setattr(A, "ROOT", str(root))
    res = A.sweep(root, R={"repos": {"workspace": str(root.parent), "safe": [str(other)]}})
    assert "lane/extra-swarm" in res["moved"], res
    assert _archived(other, "lane/extra-swarm")


def test_repo_common_retries_after_a_failed_git_lookup(tmp_path):
    repo = tmp_path / "later"
    assert A._repo_common(str(repo)) == ""
    mkrepo(repo)
    assert A._repo_common(str(repo)) == "later"


def test_a_worktree_added_while_archiving_puts_the_head_back(swarm_stack, monkeypatch):
    root = _swarm(swarm_stack)
    _job(root, "wt")
    wt, real = root / "work" / "wt", A.landing_state.archive_branch
    def racing(repo, name, **kw):
        if not wt.exists() and name == "lane/wt-swarm": git(repo, "worktree", "add", "-q", str(wt), name)
        return real(repo, name, **kw)
    monkeypatch.setattr(A.landing_state, "archive_branch", racing)
    res = A.sweep(root, R={})
    assert not res["moved"] and res["skips"]["checked-out"] == 1, res
    assert _ref(root, "lane/wt-swarm") and not _archived(root, "lane/wt-swarm")


def _archive_source(root, repo, tid, landed=True, reason="merge-parent"):
    sha = git(repo, "rev-parse", f"lane/{tid}-swarm").strip()
    main = git(repo, "rev-parse", "main").strip()
    row = ("2026-01-01T00:00Z", proof.repo_key(repo), f"lane/{tid}-swarm", sha,
           f"refs/archive/lane/{tid}-swarm", reason, main if landed else "", tid)
    with open(root / proof.LEDGER, "a") as f:
        f.write("\t".join(row) + "\n")
    git(repo, "update-ref", "-m", "archive: test", f"refs/archive/lane/{tid}-swarm", sha)
    git(repo, "update-ref", "-d", f"refs/heads/lane/{tid}-swarm")
    return sha


def test_a_train_copy_with_a_sha_suffix_of_an_archived_source_is_archived(swarm_stack):
    root = _swarm(swarm_stack)
    sha = _job(root, "src")
    _archive_source(root, root, "src")
    name = f"lane/src-train-{sha[:12]}"
    _branch(root, name, sha, "copy")

    items, skips = A.plan(root, str(root))
    assert [i["name"] for i in items] == [name], (items, dict(skips))
    assert items[0]["how"].startswith("copy of landed source lane/src-swarm")
    A.sweep(root, R={})
    assert _archived(root, name) and not _ref(root, name)


def test_a_train_copy_of_an_archived_non_landed_source_is_archived(swarm_stack):
    root = _swarm(swarm_stack)
    _branch(root, "lane/done-swarm", "main", "done")
    _status(root, "done")
    sha = _archive_source(root, root, "done", landed=False, reason="report-only, no code")
    _branch(root, "lane/done-train", sha, "copy")

    items, skips = A.plan(root, str(root))
    assert [i["name"] for i in items] == ["lane/done-train"], (items, dict(skips))
    assert items[0]["how"] == "copy of archived source lane/done-swarm (report-only, no code)"
    A.sweep(root, R={})
    assert _archived(root, "lane/done-train")


def test_an_rv_copy_of_an_archived_source_with_its_code_on_main_is_archived(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "src")
    git(root, "checkout", "-q", "-b", "lane/rv-src-swarm", "lane/src-swarm")
    (root / "rvfix.py").write_text("fixed\n")
    git(root, "add", "rvfix.py")
    git(root, "commit", "-qm", "reviewer fix")
    rvsha = git(root, "rev-parse", "lane/rv-src-swarm").strip()
    git(root, "checkout", "-q", "main")
    git(root, "cherry-pick", rvsha)
    _status(root, "rv-src")
    (root / "reports").mkdir(exist_ok=True)
    (root / "reports" / "rv-src.md").write_text("verdict\n")
    _archive_source(root, root, "src")

    items, skips = A.plan(root, str(root))
    assert [i["name"] for i in items] == ["lane/rv-src-swarm"], (items, dict(skips))
    assert skips["review-code"] == 0
    A.sweep(root, R={})
    assert _archived(root, "lane/rv-src-swarm") == rvsha


def test_an_rv_copy_of_an_archived_source_reports_and_archives_unlanded_code(swarm_stack):
    root = _swarm(swarm_stack)
    _job(root, "src")
    git(root, "checkout", "-q", "-b", "lane/rv-src-swarm", "lane/src-swarm")
    (root / "rvfix.py").write_text("not landed\n")
    git(root, "add", "rvfix.py")
    git(root, "commit", "-qm", "reviewer fix")
    rvsha = git(root, "rev-parse", "lane/rv-src-swarm").strip()
    git(root, "checkout", "-q", "main")
    _status(root, "rv-src")
    (root / "reports").mkdir(exist_ok=True)
    (root / "reports" / "rv-src.md").write_text("verdict\n")
    _archive_source(root, root, "src")

    res = A.sweep(root, R={})
    assert f"lane/rv-src-swarm\t{rvsha}" in res["review_code"], res
    assert _archived(root, "lane/rv-src-swarm") == rvsha
    log = (root / "ARCHIVE.log").read_text()
    assert "review-code" in log and "lane/rv-src-swarm" in log and rvsha in log
