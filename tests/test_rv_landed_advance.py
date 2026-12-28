import datetime as dt
import pathlib

from conftest import git, lane, mkrepo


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
