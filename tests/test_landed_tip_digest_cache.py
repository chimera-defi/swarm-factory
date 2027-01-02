"""landed_trio reuses a lane tip's numstat digests across main moves; a moved main still proves a copy, and a rewritten main re-reads."""
from conftest import git, mkrepo
from swarm.core.landing import proof as P


def _repo(tmp_path, names):
    repo = mkrepo(tmp_path / "repo")
    tips = {}
    for name in names:
        git(repo, "checkout", "-q", "-b", f"lane/{name}-swarm", "main")
        (repo / f"{name}.txt").write_text(f"{name} work\n")
        git(repo, "add", f"{name}.txt")
        git(repo, "commit", "-qm", f"{name} work")
        tips[name] = git(repo, "rev-parse", f"lane/{name}-swarm").strip()
        git(repo, "checkout", "-q", "main")
    return repo, tips


def _pass(root, repo, tips):
    with P.ref_pass():
        return {name: P.landed_trio(root, repo, f"lane/{name}-swarm", tip, "main")[2] for name, tip in tips.items()}


def test_a_moved_main_reuses_tip_digests_and_runs_no_per_lane_git(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    root = tmp_path / "state"
    repo, tips = _repo(tmp_path, ("a", "b", "c"))
    assert _pass(root, repo, tips) == {name: "" for name in tips}

    (repo / "m.txt").write_text("main moves\n"); git(repo, "add", "m.txt"); git(repo, "commit", "-qm", "main moves")
    main = git(repo, "rev-parse", "main").strip()
    digests, calls, real_d, real_run = [], [], P._numstat_digests, P._run
    def spy_digests(repo_, *revs):
        digests.append(revs)
        return real_d(repo_, *revs)
    def spy_run(repo_, *a):
        calls.append(a)
        return real_run(repo_, *a)
    monkeypatch.setattr(P, "_numstat_digests", spy_digests)
    monkeypatch.setattr(P, "_run", spy_run)
    assert _pass(root, repo, tips) == {name: "" for name in tips}
    assert not any(r[0] == f"{main}..{tip}" for r in digests for tip in tips.values()), digests
    assert sum(a and a[0] == "merge-base" for a in calls) <= 1, calls

    git(repo, "cherry-pick", tips["b"])
    assert _pass(root, repo, tips)["b"], "a copy on the moved main is still proven"


def test_a_rewritten_main_recomputes_the_tip_digests(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    root = tmp_path / "state"
    repo, tips = _repo(tmp_path, ("a",))
    base = git(repo, "rev-parse", "main").strip()
    (repo / "m.txt").write_text("main moves\n"); git(repo, "add", "m.txt"); git(repo, "commit", "-qm", "main moves")
    assert _pass(root, repo, tips) == {"a": ""}
    git(repo, "reset", "--hard", "-q", base)
    (repo / "other.txt").write_text("other\n"); git(repo, "add", "other.txt"); git(repo, "commit", "-qm", "rewritten")
    main = git(repo, "rev-parse", "main").strip()
    calls, real = [], P._numstat_digests
    monkeypatch.setattr(P, "_numstat_digests", lambda repo_, *revs: (calls.append(revs), real(repo_, *revs))[1])
    assert _pass(root, repo, tips) == {"a": ""}
    assert (f"{main}..{tips['a']}",) in calls, calls
