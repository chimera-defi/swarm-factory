"""The land-ready pass reads worktrees and refs in batches for one pass only: one worktree list per repo, one for-each-ref per repo."""
import os
import pathlib
from collections import Counter

from conftest import git, mkrepo

from swarm.core.landing import proof, ready, state as landing_state


def _repo_with_lanes(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    (tmp_path / "root" / "out").mkdir(parents=True)
    for tid in ("aa", "bb", "cc"):
        git(repo, "checkout", "-q", "-b", f"lane/{tid}-swarm", "main")
        (repo / f"{tid}.txt").write_text(tid + "\n")
        git(repo, "add", f"{tid}.txt")
        git(repo, "commit", "-qm", tid)
        git(repo, "checkout", "-q", "main")
        git(repo, "worktree", "add", "-q", str(tmp_path / "root" / "work" / tid), f"lane/{tid}-swarm")
    return repo, tmp_path / "root"


def _counting(monkeypatch):
    calls = []
    real = landing_state.run_git

    def run(repo_dir, *args, **kw):
        calls.append(args)
        return real(repo_dir, *args, **kw)

    monkeypatch.setattr(landing_state, "run_git", run)
    return calls


def test_rows_reads_worktrees_and_refs_in_one_call_per_repo(tmp_path, monkeypatch):
    repo, root = _repo_with_lanes(tmp_path)
    monkeypatch.setattr(ready, "ROOT", root)
    monkeypatch.setattr(ready, "LANDED", set())
    monkeypatch.setattr(ready.config, "unowned", lambda: set())
    calls = _counting(monkeypatch)

    rows = ready.rows([str(repo)])

    assert {r[1] for r in rows} == {"lane/aa-swarm", "lane/bb-swarm", "lane/cc-swarm"}
    cmds = Counter(a[0] for a in calls)
    assert cmds["worktree"] == 1, cmds
    assert sum(1 for a in calls if a[:2] == ("rev-parse", "--abbrev-ref")) == 0
    assert sum(1 for a in calls if a[:2] == ("rev-parse", "--git-common-dir")) == 0
    assert cmds["for-each-ref"] <= 2, cmds   # one pass ref snapshot plus the tidied-branches query


def test_report_only_and_empty_branches_are_not_landing_rows(tmp_path, monkeypatch):
    repo, root = _repo_with_lanes(tmp_path)
    for tid, path, text, extra in (("rpt", "reports/rpt.md", "report\n", ()), ("empty", None, None, ("--allow-empty",))):
        git(repo, "checkout", "-q", "-b", f"lane/{tid}-swarm", "main")
        if path:
            (repo / path).parent.mkdir(exist_ok=True)
            (repo / path).write_text(text)
            git(repo, "add", path)
        git(repo, "commit", "-qm", tid, *extra)
        git(repo, "checkout", "-q", "main")
        git(repo, "worktree", "add", "-q", str(root / "work" / tid), f"lane/{tid}-swarm")
    monkeypatch.setattr(ready, "ROOT", root)
    monkeypatch.setattr(ready, "LANDED", set())
    monkeypatch.setattr(ready.config, "unowned", lambda: set())

    rows = ready.rows([str(repo)])

    assert "lane/aa-swarm" in {r[1] for r in rows}
    assert "lane/rpt-swarm" not in {r[1] for r in rows}
    assert "lane/empty-swarm" not in {r[1] for r in rows}


def test_ref_cache_is_one_call_per_repo_and_never_outlives_the_pass(tmp_path, monkeypatch):
    repo, _ = _repo_with_lanes(tmp_path)
    calls = _counting(monkeypatch)

    with proof.ref_pass():
        assert proof._rev(repo, "main") == git(repo, "rev-parse", "main").strip()
        assert proof._rev(repo, "lane/aa-swarm") == git(repo, "rev-parse", "lane/aa-swarm").strip()
        assert proof.lane_ref(repo, "lane/bb-swarm") == "refs/heads/lane/bb-swarm"
        assert proof.archived(repo) == {}
    assert sum(1 for a in calls if a[0] == "for-each-ref") == 1
    assert sum(1 for a in calls if a[0] == "rev-parse") == 0

    git(repo, "checkout", "-q", "main")
    (repo / "new.txt").write_text("new\n")
    git(repo, "add", "new.txt")
    git(repo, "commit", "-qm", "advance main")
    new = git(repo, "rev-parse", "main").strip()
    assert proof._rev(repo, "main") == new
    with proof.ref_pass():
        assert proof._rev(repo, "main") == new


def test_mark_landed_judges_the_tip_after_refs_are_loaded(tmp_path, monkeypatch):
    repo, root = _repo_with_lanes(tmp_path)
    monkeypatch.setattr(ready, "ROOT", root)
    monkeypatch.setattr(ready, "LANDED", set())
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge aa", "lane/aa-swarm")
    wt = root / "work" / "aa"
    with proof.ref_pass():
        assert proof._rev(repo, "lane/aa-swarm") == git(repo, "rev-parse", "lane/aa-swarm").strip()
        (wt / "late.txt").write_text("late\n")
        git(wt, "add", "late.txt")
        git(wt, "commit", "-qm", "late work")
        moved = git(repo, "rev-parse", "lane/aa-swarm").strip()
        assert moved != git(repo, "rev-parse", "main").strip()
        assert not proof.landed_file(root).exists()
        assert ready.mark_landed("lane/aa-swarm", str(repo), "main") is False
        assert not proof.landed_file(root).exists() or "lane/aa-swarm" not in proof.landed_set(root)
        assert proof.pass_active()
        git(repo, "merge", "--no-ff", "-q", "-m", "merge late", "lane/aa-swarm")
        assert ready.mark_landed("lane/aa-swarm", str(repo), "main") is True
        assert "lane/aa-swarm" in proof.landed_set(root)


def test_a_lockfile_only_branch_is_not_ready(tmp_path, monkeypatch):
    from fixtures_land import ready as put_ready
    repo, root = _repo_with_lanes(tmp_path)
    git(repo, "checkout", "-q", "-b", "lane/lock-swarm", "main")
    (repo / "uv.lock").write_text("lock\n")
    git(repo, "add", "uv.lock"); git(repo, "commit", "-qm", "refresh lock")
    git(repo, "checkout", "-q", "main")
    (repo / "main.txt").write_text("advance\n")
    git(repo, "add", "main.txt"); git(repo, "commit", "-qm", "advance main")
    git(repo, "worktree", "add", "-q", str(root / "work" / "lock"), "lane/lock-swarm")
    put_ready(root, "lock")
    monkeypatch.setattr(ready, "ROOT", root)
    monkeypatch.setattr(ready, "LANDED", set())
    monkeypatch.setattr(ready.config, "unowned", lambda: set())
    row = next(r for r in ready.rows([str(repo)]) if r[1] == "lane/lock-swarm")
    assert row[5] == "" and row[6] == ready.LOCKFILE_ONLY, row


def test_a_branch_renamed_out_of_lane_is_not_a_landing_row(tmp_path, monkeypatch):
    repo, root = _repo_with_lanes(tmp_path)
    git(repo, "checkout", "-q", "-b", "feature/zz", "main")
    (repo / "zz.txt").write_text("zz\n")
    git(repo, "add", "zz.txt"); git(repo, "commit", "-qm", "zz")
    git(repo, "checkout", "-q", "main")
    git(repo, "worktree", "add", "-q", str(root / "work" / "zz"), "feature/zz")
    monkeypatch.setattr(ready, "ROOT", root)
    monkeypatch.setattr(ready, "LANDED", set())
    monkeypatch.setattr(ready.config, "unowned", lambda: set())
    names = {r[1] for r in ready.rows([str(repo)])}
    assert "feature/zz" not in names


def test_save_table_leaves_out_repos_nothing_may_land(tmp_path, monkeypatch):
    """f1223-14: land_skip and operator-hold repos leave READY and count as held, not as waiting branches."""
    repo = mkrepo(tmp_path / "repo")
    fake = [("repo", "lane/x-swarm", "1", "land", "none", "READY", "", str(repo), "x")]
    monkeypatch.setattr(ready, "rows", lambda repos, skip_no_code=True: fake)
    root = tmp_path / "root"
    root.mkdir()
    ready.save_table(root, {"land_skip": [str(repo)]})
    text = (root / "LAND_READY.tsv").read_text()
    assert "READY" not in text and "# held (nothing may land): 1" in text, text
    ready.save_table(root, {})
    text = (root / "LAND_READY.tsv").read_text()
    assert "READY" in text and "# held" not in text, text


def test_save_table_swaps_land_ready_in_one_replace(tmp_path, monkeypatch):
    """LAND_READY.tsv is written beside itself and swapped in with one os.replace; the old table stays whole until then."""
    fake = [("repo", "lane/x-swarm", "1", "land", "none", "READY", "", str(tmp_path), "x")]
    monkeypatch.setattr(ready, "rows", lambda repos, skip_no_code=True: fake)
    root = tmp_path / "root"
    root.mkdir()
    target = landing_state.ready_path(root)
    target.write_text("OLD\n")
    seen = []
    real = os.replace

    def spy(src, dst):
        seen.append((pathlib.Path(dst).read_text(), pathlib.Path(src).read_text()))
        real(src, dst)

    monkeypatch.setattr(ready.os, "replace", spy)
    ready.save_table(root, {})
    assert len(seen) == 1, seen
    old, new = seen[0]
    assert old == "OLD\n" and "READY" in new
    assert target.read_text() == new
