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


def _drop(root, tid, why, *branches):
    extra = [x for b in branches for x in ("--branch", b)]
    return subprocess.run([sys.executable, str(REPO / "swarm"), "drop", tid, "--why", why, *extra],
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
    root = _root(swarm_stack, tmp_path, repos={"workspace": str(tmp_path), "public": ["repo", "tools-repo"]})
    repo, other = mkrepo(tmp_path / "repo"), mkrepo(tmp_path / "tools-repo")
    git(other, "checkout", "-qb", "lane/host-fix-swarm", "main")
    sha = commit(other, "host fix", 1700000000)
    git(other, "checkout", "-q", "main")
    git(other, "merge", "-q", "--no-ff", "-m", "land host fix", "lane/host-fix-swarm")
    _brief(root, "queue", "cs932", repo)
    r = _drop(root, "cs932", "landed:" + sha)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "tools-repo" in (root / "dropped.tsv").read_text()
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


def test_drop_records_any_branch_name_given_with_branch_for_queued_and_ended_jobs(swarm_stack, tmp_path):
    root = _root(swarm_stack, tmp_path)
    repo = mkrepo(tmp_path / "repo")
    _brief(root, "queue", "bx1", repo)
    r = _drop(root, "bx1", "void: no net change", "lane/bx1-train-6b3f36418663", "rb/odd-name-free")
    assert r.returncode == 0, (r.stdout, r.stderr)
    text = (root / "dropped.tsv").read_text()
    assert "lane/bx1-train-6b3f36418663\tvoid: no net change" in text
    assert "rb/odd-name-free\tvoid: no net change" in text
    (root / "STATUS.tsv").write_text("2026-12-24T13:14Z\tplain\tbx2\tok\tcommits=1\t2026-12-24T13:14Z\n")
    r = _drop(root, "bx2", "void: no net change", "lane/bx2-train-83f22871284d")
    assert r.returncode == 0 and "closed bx2" in r.stdout, (r.stdout, r.stderr)
    assert "lane/bx2-train-83f22871284d\tvoid: no net change" in (root / "dropped.tsv").read_text()
    r = _drop(root, "bx2", "void: no net change", "has space")
    assert r.returncode != 0 and "--branch takes a branch name" in r.stderr, r.stderr


def test_drop_records_a_branch_unlanded_lists_when_it_has_no_brief_and_keeps_the_branch(swarm_stack, tmp_path):
    import json, time
    root = _root(swarm_stack, tmp_path)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "branch", "lane/rv-part-scripts-train-swarm", "main")
    (root / "unlanded_rows.json").write_text(json.dumps({"at": time.time(), "rows": [
        {"id": "rv-part-scripts-train", "repo": "repo", "branch": "lane/rv-part-scripts-train-swarm", "age": "2.0h", "verdict": "land", "reason": "x"}]}))
    r = _drop(root, "rv-part-scripts-train", "void: reviewer branch holds no unlanded code")
    assert r.returncode == 0 and "dropped rv-part-scripts-train (no brief" in r.stdout, (r.stdout, r.stderr)
    assert "lane/rv-part-scripts-train-swarm\tvoid: reviewer branch holds no unlanded code" in (root / "dropped.tsv").read_text()
    assert "rv-part-scripts-train" in (root / "STATUS.tsv").read_text()
    assert git(repo, "rev-parse", "--verify", "-q", "lane/rv-part-scripts-train-swarm").strip()
    r = _drop(root, "rv-not-listed-1231", "void: nothing")
    assert r.returncode != 0 and "no brief rv-not-listed-1231 in the queue" in r.stderr, r.stderr


def test_report_reason_needs_an_existing_file_and_running_or_unknown_drops_say_what_to_do(swarm_stack, tmp_path):
    root = _root(swarm_stack, tmp_path)
    repo = mkrepo(tmp_path / "repo")
    (repo / "reports").mkdir()
    (repo / "reports" / "answer.md").write_text("answer\n")
    _brief(root, "queue", "xask-1", repo)
    r = _drop(root, "xask-1", "report:reports/answer.md")
    assert r.returncode == 0 and (root / "done" / "xask-1.md").exists(), (r.stdout, r.stderr)
    assert "lane/xask-1-swarm\treport:reports/answer.md" in (root / "dropped.tsv").read_text()
    _brief(root, "queue", "xask-2", repo)
    r = _drop(root, "xask-2", "report:reports/missing.md")
    assert r.returncode != 0 and "is not a file" in r.stderr, r.stderr
    _brief(root, "taken", "run-1", repo)
    r = _drop(root, "run-1", "superseded-by:PR-7")
    assert r.returncode != 0 and "swarm cancel run-1 --why" in r.stderr, r.stderr
    _brief(root, "queue", "succ-1", repo)
    r = _drop(root, "succ-1", "superseded-by:not-yet-queued")
    assert r.returncode != 0 and "add it first, then drop" in r.stderr, r.stderr
