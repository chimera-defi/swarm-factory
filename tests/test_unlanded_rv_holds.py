import datetime as dt
import pathlib

from conftest import commit, git, lane, mkrepo


def _rows(root, repo, now):
    from swarm.addons import unlanded
    rows = unlanded._rv_rows(root, now, {}, set(), lambda cwd: cwd)
    return [r for r in rows if r["repo"] == pathlib.Path(repo).name]


def test_rv_branches_main_holds_are_not_unlanded(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repos" / "hold")
    swarm_stack({"a": lane()}, repos={"work": str(repo)})
    root = tmp_path / "swarm"
    root.mkdir(exist_ok=True)
    (root / "STATUS.tsv").write_text("")
    from swarm.core import telemetry as T
    from swarm.core.landing import proof
    from swarm.addons import unlanded
    monkeypatch.setattr(T, "ROOT", root)
    now = dt.datetime.now(dt.timezone.utc)
    old = now.timestamp() - 2 * 3600

    # main holds the patch as commit M; the build lane is archived on a main tip that contains it
    (pathlib.Path(repo) / "code.py").write_text("one")
    git(repo, "add", "code.py")
    m = git(repo, "commit", "-qm", "port", env={"GIT_AUTHOR_DATE": f"@{old} +0000", "GIT_COMMITTER_DATE": f"@{old} +0000"}).strip()
    main_tip = git(repo, "rev-parse", "main").strip()
    git(repo, "update-ref", "refs/archive/lane/hold-swarm", main_tip)

    # the reviewer branch re-applies the same patch under another subject and time
    git(repo, "checkout", "-q", "-b", "lane/rv-hold-swarm", git(repo, "rev-parse", "main~1").strip())
    (pathlib.Path(repo) / "code.py").write_text("one")
    git(repo, "add", "code.py")
    x = git(repo, "commit", "-qm", "other subject", env={"GIT_AUTHOR_DATE": f"@{old + 60} +0000", "GIT_COMMITTER_DATE": f"@{old + 60} +0000"}).strip()
    f = proof.done_facts(repo, "main", root)
    assert unlanded._rv_commits(repo, f, "lane/rv-hold-swarm", "lane/hold-swarm") == []

    # a branch whose net diff is report-only is not unlanded even when its own commits touch code
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "lane/rv-report-swarm", "main")
    (pathlib.Path(repo) / "z.py").write_text("x")
    git(repo, "add", "z.py")
    git(repo, "commit", "-qm", "add code", env={"GIT_COMMITTER_DATE": f"@{old + 120} +0000"})
    git(repo, "rm", "-q", "z.py")
    git(repo, "commit", "-qm", "drop code", env={"GIT_COMMITTER_DATE": f"@{old + 180} +0000"})
    (root / "REVIEW_rv-report.md").write_text("r")
    (pathlib.Path(repo) / "REVIEW_rv-report-swarm.md").write_text("r")
    git(repo, "add", "REVIEW_rv-report-swarm.md")
    git(repo, "commit", "-qm", "report", env={"GIT_COMMITTER_DATE": f"@{old + 200} +0000"})
    assert _rows(root, repo, now) == []

    # a branch whose review job the ledger marks landed is not unlanded
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "lane/rv-landed-swarm", "main")
    (pathlib.Path(repo) / "w.py").write_text("y")
    git(repo, "add", "w.py")
    git(repo, "commit", "-qm", "own code", env={"GIT_COMMITTER_DATE": f"@{old + 300} +0000"})
    con = T.connect()
    try:
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES ('rv-landed', 'a', 'build', 1, '', '', '')")
        con.execute("UPDATE jobs SET landed=1 WHERE job='rv-landed'")
        con.commit()
    finally:
        con.close()
    assert _rows(root, repo, now) == []


def test_rv_commit_cherry_picked_to_main_with_a_different_patch_is_not_unlanded(swarm_stack, tmp_path):
    repo = mkrepo(tmp_path / "repos" / "picked")
    swarm_stack({"a": lane()}, repos={"work": str(repo)})
    root = tmp_path / "swarm"
    root.mkdir(exist_ok=True)
    (root / "STATUS.tsv").write_text("")
    from swarm.core.landing import proof
    from swarm.addons import unlanded
    old = dt.datetime.now(dt.timezone.utc).timestamp() - 2 * 3600

    git(repo, "checkout", "-q", "-b", "lane/rv-picked-swarm")
    (pathlib.Path(repo) / "code.py").write_text("one\n# review tweak")
    git(repo, "add", "code.py")
    git(repo, "commit", "-qm", "reviewer fix", env={"GIT_AUTHOR_DATE": f"@{old} +0000", "GIT_COMMITTER_DATE": f"@{old} +0000"})
    r = git(repo, "rev-parse", "HEAD").strip()

    git(repo, "checkout", "-q", "main")
    (pathlib.Path(repo) / "code.py").write_text("one\n# landed differently")
    git(repo, "add", "code.py")
    git(repo, "commit", "-qm", f"land the reviewer fix\n\n(cherry picked from commit {r})",
        env={"GIT_AUTHOR_DATE": f"@{old + 60} +0000", "GIT_COMMITTER_DATE": f"@{old + 60} +0000"})

    f = proof.done_facts(repo, "main", root)
    assert unlanded._rv_commits(repo, f, "lane/rv-picked-swarm", "") == []


def test_rv_commit_ported_onto_the_build_lane_is_not_unlanded(swarm_stack, tmp_path):
    repo = mkrepo(tmp_path / "repos" / "ported")
    swarm_stack({"a": lane()}, repos={"work": str(repo)})
    root = tmp_path / "swarm"
    root.mkdir(exist_ok=True)
    (root / "STATUS.tsv").write_text("")
    from swarm.core.landing import proof
    from swarm.addons import unlanded
    old = dt.datetime.now(dt.timezone.utc).timestamp() - 2 * 3600
    when = f"@{old} +0000"

    git(repo, "checkout", "-q", "-b", "lane/hold-swarm")
    (pathlib.Path(repo) / "code.py").write_text("one")
    git(repo, "add", "code.py")
    git(repo, "commit", "-qm", "fix the gate", env={"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})

    git(repo, "checkout", "-q", "-b", "lane/rv-hold-swarm", "main")
    (pathlib.Path(repo) / "code.py").write_text("one\n# reviewer's own wording")
    git(repo, "add", "code.py")
    git(repo, "commit", "-qm", "fix the gate", env={"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})

    f = proof.done_facts(repo, "main", root)
    assert unlanded._rv_commits(repo, f, "lane/rv-hold-swarm", "lane/hold-swarm") == []


def test_rv_branch_whose_net_content_main_holds_under_another_commit_is_not_listed(swarm_stack, tmp_path):
    repo = mkrepo(tmp_path / "repos" / "netcontent")
    swarm_stack({"a": lane()}, repos={"work": str(repo)})
    root = tmp_path / "swarm"
    root.mkdir(exist_ok=True)
    (root / "STATUS.tsv").write_text("")
    from swarm.addons import unlanded
    now = dt.datetime.now(dt.timezone.utc)
    old = now.timestamp() - 2 * 3600
    for i in range(5):
        job = f"rv-net-{i}"
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        (pathlib.Path(repo) / f"f{i}.py").write_text("one\n")
        git(repo, "add", f"f{i}.py")
        git(repo, "commit", "-qm", "step one", env={"GIT_AUTHOR_DATE": f"@{old} +0000", "GIT_COMMITTER_DATE": f"@{old} +0000"})
        (pathlib.Path(repo) / f"f{i}.py").write_text("one\ntwo\n")
        git(repo, "add", f"f{i}.py")
        git(repo, "commit", "-qm", "step two", env={"GIT_AUTHOR_DATE": f"@{old + 60} +0000", "GIT_COMMITTER_DATE": f"@{old + 60} +0000"})
        git(repo, "checkout", "-q", "main")
        (pathlib.Path(repo) / f"f{i}.py").write_text("one\ntwo\n")
        git(repo, "add", f"f{i}.py")
        git(repo, "commit", "-qm", f"squashed port {i}", env={"GIT_AUTHOR_DATE": f"@{old + 120} +0000", "GIT_COMMITTER_DATE": f"@{old + 120} +0000"})
    assert _rows(root, repo, now) == []

def test_rv_branch_that_kept_committing_after_its_job_landed_is_still_listed(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repos" / "adv")
    swarm_stack({"a": lane()}, repos={"work": str(repo)})
    root = tmp_path / "swarm"
    root.mkdir(exist_ok=True)
    (root / "STATUS.tsv").write_text("")
    from swarm.core import telemetry as T
    from swarm.addons import unlanded
    monkeypatch.setattr(T, "ROOT", root)
    now = dt.datetime.now(dt.timezone.utc)
    old = int(now.timestamp()) - 2 * 3600   # whole seconds: git misparses a fractional @epoch and dates the commit in the future

    git(repo, "checkout", "-q", "-b", "lane/rv-adv-swarm", "main")
    (pathlib.Path(repo) / "one.py").write_text("one")
    git(repo, "add", "one.py")
    git(repo, "commit", "-qm", "landed part", env={"GIT_COMMITTER_DATE": f"@{old} +0000"})
    landed = git(repo, "rev-parse", "HEAD").strip()
    (pathlib.Path(repo) / "two.py").write_text("two")
    git(repo, "add", "two.py")
    git(repo, "commit", "-qm", "later work", env={"GIT_COMMITTER_DATE": f"@{old + 60} +0000"})

    con = T.connect()
    try:
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES ('rv-adv', 'a', 'review', 1, ?, '', '')", (landed,))
        con.execute("UPDATE jobs SET landed=1 WHERE job='rv-adv'")
        con.commit()
    finally:
        con.close()

    rows = unlanded._rv_rows(root, now, {}, set(), lambda cwd: cwd)
    assert [r["id"] for r in rows if r["repo"] == "adv"] == ["rv-adv"], rows
