"""swarm drop accepts true landed/superseding reasons, and unlanded lists the work waiting to land."""
import datetime as dt
import os
import subprocess
import sys

from conftest import REPO, commit, git, lane, mkrepo


def _root(swarm_stack, tmp_path, **kw):
    st = swarm_stack({"plain": lane()}, **kw)
    (st.root / "LAND_READY.tsv").write_text("")
    return st.root


def _brief(root, place, tid, repo):
    (root / place).mkdir(exist_ok=True)
    (root / place / f"{tid}.md").write_text(f"cwd: {repo}\nlane: plain\nfix {tid}\n")


def _drop(root, tid, why):
    return subprocess.run([sys.executable, str(REPO / "swarm"), "drop", tid, "--why", why],
                          capture_output=True, text=True, env=dict(os.environ))


def test_superseded_by_accepts_local_origin_rv_and_pr_refs_in_the_brief_repo(swarm_stack, tmp_path):
    root = _root(swarm_stack, tmp_path)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-qb", "fix/local-land-1226")
    git(repo, "checkout", "-q", "main")
    git(repo, "update-ref", "refs/remotes/origin/fix/remote-land-1226", "HEAD")
    git(repo, "update-ref", "refs/heads/lane/rv-ask-recite-1226-swarm", "HEAD")
    for i, target in enumerate(("fix/local-land-1226", "fix/remote-land-1226", "rv-ask-recite-1226-swarm", "PR-495")):
        tid = f"drop{i}"
        _brief(root, "queue", tid, repo)
        r = _drop(root, tid, f"superseded-by:{target}")
        assert r.returncode == 0, (target, r.stdout, r.stderr)
        assert (root / "done" / f"{tid}.md").exists()
    _brief(root, "queue", "bogus", repo)
    r = _drop(root, "bogus", "superseded-by:no-such-ref")
    assert r.returncode != 0 and "drop: bogus:" in r.stderr, r.stderr
    (root / "STATUS.tsv").write_text("2026-12-24T13:14Z\tplain\trv-ask-recite-1226\tok\tcommits=1\t2026-12-24T13:14Z\n")
    r = _drop(root, "rv-ask-recite-1226", "superseded-by:PR-495")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "lane/rv-ask-recite-1226-swarm\tsuperseded-by:PR-495" in (root / "dropped.tsv").read_text()


def test_landed_sha_in_another_configured_repo_is_accepted_and_recorded(swarm_stack, tmp_path):
    root = _root(swarm_stack, tmp_path, repos={"workspace": str(tmp_path), "public": ["repo", "host-tools"]})
    repo, other = mkrepo(tmp_path / "repo"), mkrepo(tmp_path / "host-tools")
    git(other, "checkout", "-qb", "lane/host-fix-swarm", "main")
    sha = commit(other, "host fix", 1700000000)
    git(other, "checkout", "-q", "main")
    git(other, "merge", "-q", "--no-ff", "-m", "land host fix", "lane/host-fix-swarm")
    _brief(root, "queue", "cs932", repo)
    r = _drop(root, "cs932", "landed:" + sha)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "host-tools" in (root / "dropped.tsv").read_text()
    assert f"landed:{sha}" in (root / "dropped.tsv").read_text()
    _brief(root, "queue", "unknown-sha", repo)
    r = _drop(root, "unknown-sha", "landed:" + "0" * 40)
    assert r.returncode != 0, (r.stdout, r.stderr)
    git(repo, "checkout", "-qb", "lane/rewrapped-swarm", "main")
    sha = commit(repo, "rewrapped work", 1700000000)
    git(repo, "checkout", "-q", "main")
    git(repo, "cherry-pick", "-x", sha)
    _brief(root, "queue", "card-934", repo)
    r = _drop(root, "card-934", "landed:" + sha)
    assert r.returncode == 0, (r.stdout, r.stderr)
