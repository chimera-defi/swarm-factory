"""credit_lands caches repo_of's repo_key/lane_tips per process, not once per pass."""
import datetime as dt

from conftest import git, mkrepo
from swarm.core import task as core, telemetry as T
from swarm.core.landing import proof as lp


def test_repo_of_reads_once_across_two_credit_passes(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "f.txt").write_text("x\n")
    git(repo, "add", "f.txt")
    git(repo, "commit", "-qm", "work")
    tip = git(repo, "rev-parse", "lane/foo-swarm").strip()
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge lane/foo-swarm", "lane/foo-swarm")

    root = tmp_path / "root"
    (root / "done").mkdir(parents=True)
    for brief in ("foo", "bar"):
        (root / "done" / f"{brief}.md").write_text(f"cwd: {repo}\nlane: any\nfix\n")
    db = root / "telemetry.db"
    con = T.connect(path=db)
    con.execute("INSERT INTO jobs (id, job, brief_id, success, head_sha, base_sha, ended) VALUES ('j1','foo','foo',1,?,?,'2099-12-26T01:00Z')", (tip, tip))
    con.execute("INSERT INTO jobs (id, job, brief_id, success, head_sha, base_sha, ended) VALUES ('j2','foo','bar',1,?,?,'2099-12-26T01:00Z')", (tip, tip))
    con.commit()
    for brief in ("foo", "bar"):
        core.open_task(db, brief, project="p", branch="lane/foo-swarm")
        core.set_step(db, brief, "built")

    calls = []
    real = lp.lane_tips

    def counting(key):
        calls.append(key)
        return real(key)

    monkeypatch.setattr(lp, "lane_tips", counting)
    T._REPO_LANDING.clear()
    now = dt.datetime(2099, 12, 26, 2, 0, tzinfo=dt.timezone.utc)
    assert T.credit_lands(con, root=root, now=now, briefs=["foo"], cwds={"foo": str(repo)}) == 1
    assert T.credit_lands(con, root=root, now=now, briefs=["bar"], cwds={"foo": str(repo)}) == 1
    con.close()
    assert len(calls) == 1, f"lane_tips read {len(calls)} times across two passes"


def test_default_branch_in_pass_uses_refs_without_revparse_probes(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo2")
    sha = git(repo, "rev-parse", "main").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    calls = []
    real = T.rebase.git
    def spy(cwd, *a):
        calls.append(a)
        return real(cwd, *a)
    monkeypatch.setattr(T.rebase, "git", spy)
    with lp.ref_pass():
        assert T._default_branch_in_pass(str(repo)) == T.rebase.default_branch(str(repo)) == "main"
    assert calls == [("symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD")], calls


def test_repo_landing_reads_merged_lane_refs_only_when_membership_is_asked(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo3")
    git(repo, "branch", "lane/x-swarm", "main")
    calls = []
    real = T.rebase.git
    def spy(cwd, *a):
        calls.append(a)
        return real(cwd, *a)
    monkeypatch.setattr(T.rebase, "git", spy)
    T._REPO_LANDING.clear()
    with lp.ref_pass():
        main, merged, _tips = T._repo_landing(str(repo))
        assert main == "main"
        assert not any(a and a[0] == "for-each-ref" for a in calls), calls
        assert "lane/x-swarm" in merged
        assert sum(a and a[0] == "for-each-ref" for a in calls) == 1, calls
        assert "lane/x-swarm" in merged
        assert sum(a and a[0] == "for-each-ref" for a in calls) == 1, calls
