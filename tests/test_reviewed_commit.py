"""The train merges what was reviewed: a branch that got other changes after its review is not ready and is reviewed again."""
import subprocess

import pytest

import land_ready, ops_loop, run

ENV = ["-c", "user.name=t", "-c", "user.email=t@t"]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r, root = tmp_path / "repo", tmp_path / "swarm"; r.mkdir()
    for d in ("done", "queue", "queue-merged", "taken", "out", "work"): (root / d).mkdir(parents=True)
    g = lambda *a: subprocess.run(["git", "-C", str(r), *ENV, *a], capture_output=True, text=True, check=True).stdout.strip()
    def commit(name, text, br="lane/a-1-swarm"):
        g("checkout", "-q", br); (r / name).write_text(text); g("add", name); g("commit", "-qm", name); g("checkout", "-q", "--detach"); return g("rev-parse", "HEAD")
    g("init", "-q", "-b", "main"); g("commit", "-q", "--allow-empty", "-m", "start"); commit("f", "1\n", "main"); g("branch", "lane/a-1-swarm"); tip = commit("g", "new\n")
    for m in (land_ready, ops_loop): monkeypatch.setattr(m, "ROOT", root)
    monkeypatch.setattr(land_ready, "LANDED_F", root / "landed.txt"); monkeypatch.setattr(land_ready, "LANDED", set())
    def review(rid, sha, verdict="land", box=""):
        (root / "done" / f"{rid}.md").write_text(f"cwd: {r}\nlane: any\ncommit: {sha}\nReview.\n")
        (root / "out" / f"{rid}.x.log").write_text(f"VERDICT: {verdict}\n")
    ready = lambda: next((x[5], x[6]) for x in land_ready.rows([str(r)]) if x[1] == "lane/a-1-swarm")
    (root / "STATUS.tsv").write_text("12:00Z\tx\ta-1\tok\tcommits=1\t2026-12-23T12:00Z\n")
    review("rv-a-1", tip)
    return type("R", (), dict(g=staticmethod(g), commit=staticmethod(commit), review=staticmethod(review), ready=staticmethod(ready), root=root, path=r))


def test_only_the_reviewed_content_is_ready(repo):
    assert repo.ready() == ("READY", "")
    late = repo.commit("h", "not reviewed\n")
    assert repo.ready() == ("", land_ready.CHANGED)
    repo.review("rv-a-1-rq", late, "drop - breaks x"); assert repo.ready() == ("", land_ready.CHANGED), "the old land does not outvote it"
    repo.review("rv-a-1-rq-rq", late); assert repo.ready()[0] == "READY"


def test_every_kind_of_change_needs_a_new_review(repo):
    g, tip, br = repo.g, repo.g("rev-parse", "lane/a-1-swarm"), "lane/a-1-swarm"
    fix = repo.commit("g", "if a:\n    b()\n    c()\n"); repo.review("rv-a-1-rq", fix); assert repo.ready()[0] == "READY"
    g("branch", "-f", br, tip); repo.review("rv-a-1", fix); assert repo.ready() == ("", land_ready.CHANGED), "the reviewed fix is gone"
    g("branch", "-f", br, fix); repo.commit("g", "if a:\n    b()\nc()\n"); assert repo.ready()[0] == "", "only the indentation changed"
    g("branch", "-f", br, fix); repo.commit("m", "main moved\n", "main"); g("checkout", "-q", br); g("merge", "-q", "--no-ff", "--no-commit", "main")
    (repo.path / "extra").write_text("x\n"); g("add", "extra"); g("commit", "-qm", "join"); g("checkout", "-q", "--detach"); assert repo.ready()[0] == "", "an edit inside a merge commit"
    g("branch", "-f", br, fix); g("checkout", "-q", br); g("merge", "-q", "--no-ff", "-m", "join", "main"); g("checkout", "-q", "--detach"); assert repo.ready()[0] == "READY", "a plain merge of main changes nothing"


def test_a_clean_rebase_keeps_its_review(repo):
    repo.commit("m", "main moved\n", "main"); repo.g("rebase", "-q", "main", "lane/a-1-swarm"); repo.g("checkout", "-q", "--detach"); assert repo.ready() == ("READY", "")
    repo.g("branch", "up", "main"); up = repo.commit("n", "origin is ahead\n", "up"); repo.g("update-ref", "refs/remotes/origin/main", up)
    repo.g("rebase", "-q", "up", "lane/a-1-swarm"); repo.g("checkout", "-q", "--detach"); assert repo.ready() == ("READY", ""), "restacked onto origin's main"


def test_a_review_without_a_commit_counts_as_before(repo):
    (repo.root / "done/rv-a-1.md").write_text("cwd: /x\nlane: any\nReview.\n"); repo.commit("h", "x\n"); assert repo.ready() == ("READY", "")


def test_a_continued_review_counts_for_the_commit_of_its_first_brief(repo):
    late = repo.commit("h", "x\n"); repo.review("rv-a-1-rq", late, "none")
    (repo.root / "done/rv-a-1-rq-cont.md").write_text("cwd: /x\nlane: any\nContinue rv-a-1-rq.\n"); (repo.root / "out/rv-a-1-rq-cont.x.log").write_text("VERDICT: land\n")
    assert repo.ready()[0] == "READY"
    repo.commit("i", "y\n"); assert repo.ready() == ("", land_ready.CHANGED), "and for no later one"


def test_a_change_is_seen_when_the_fork_point_is_the_branch_itself(repo):
    first = repo.g("rev-parse", "lane/a-1-swarm"); repo.commit("h", "x\n")
    assert land_ready.reviewed_as_is(str(repo.path), "lane/a-1-swarm", "lane/a-1-swarm", "a-1", repo.root) == ([], ["rv-a-1"]), first


def test_a_changed_branch_is_reviewed_again_once(repo, monkeypatch):
    late = repo.commit("h.py", "x = 1\n"); made = []
    (repo.root / "LAND_READY.tsv").write_text("".join("\t".join(x[:7]) + "\n" for x in land_ready.rows([str(repo.path)])))
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(repo.path)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    def add(rid, text): made.append((rid, f"commit: {late}" in text)); (repo.root / "queue" / f"{rid}.md").write_text(text); return True
    monkeypatch.setattr(ops_loop, "add_brief", add)
    monkeypatch.setattr(ops_loop.swarm_run, "batched_reviews", lambda: set())
    tick = lambda: (made.clear(), ops_loop.groom_unreviewed({}), ops_loop.groom_unreviewed({}), list(made))[-1]
    assert tick() == [("rv-a-1-rq", True)]
    q = repo.root / "queue"; (q / "rv-a-1-rq-retry.md").write_text((q / "rv-a-1-rq.md").read_text()); (q / "rv-a-1-rq.md").rename(repo.root / "done/rv-a-1-rq.md")
    assert tick() == [], "its retry is still waiting"
    (q / "rv-a-1-rq-retry.md").unlink(); (repo.root / "done/rv-a-1-rq.md").rename(q / "rv-a-1-rq.md")
    (repo.root / "queue/rv-a-1-rq.md").rename(repo.root / "queue-merged/rv-a-1-rq.md")   # it ran in a bundle that gave no answer for it: asked once more
    assert tick() == [("rv-a-1-rq-rq", True)]
    (repo.root / "queue/rv-a-1-rq-rq.md").rename(repo.root / "queue-merged/rv-a-1-rq-rq.md")
    assert tick() == [], "two reviews without an answer are enough"


def test_a_dropped_state_is_not_reviewed_again(repo, monkeypatch):
    late = repo.commit("h.py", "x = 1\n"); repo.review("rv-a-1-rq", late, "drop - breaks x")
    assert land_ready.standing(str(repo.path), "main", "lane/a-1-swarm", "a-1", repo.root) == (["drop"], True)


def test_the_runner_starts_the_new_review(repo, monkeypatch):
    for k, v in dict(ROOT=repo.root, OUT=repo.root / "out", QUEUE=repo.root / "queue", TAKEN=repo.root / "taken", DONE=repo.root / "done").items(): monkeypatch.setattr(run, k, v)
    skip = lambda: run.skip_reason("rv-a-1-rq", str(repo.path), f"Independent review of commits abc..{repo.g('rev-parse', 'lane/a-1-swarm')} in this repo.\n")
    assert skip() == "review verdict already exists"
    late = repo.commit("h.py", "x = 1\n"); assert skip() is None, "the only verdict is on an older state"
    repo.review("rv-a-1-rq", late, "drop - bad"); assert skip() == "review verdict already exists"
    assert run.review_exists("a-1", str(repo.path / "gone"), "lane/a-1-swarm"), "a missing worktree says nothing about the branch"
    old = repo.g("rev-parse", "lane/a-1-swarm")
    b2 = f"cwd: {repo.path}\nlane: any\ncommit: {old}\nSecond review of the old head.\n"
    assert run.skip_reason("rv2-a-1", str(repo.path), b2) == "review verdict already exists", "the old head is reviewed"
    repo.commit("i.py", "y = 2\n")
    assert run.skip_reason("rv2-a-1", str(repo.path), b2) is None, "the branch moved past the reviewed head"


def test_a_failed_new_review_gets_its_retry(repo, monkeypatch):
    for k, v in dict(ROOT=repo.root, OUT=repo.root / "out", QUEUE=repo.root / "queue", TAKEN=repo.root / "taken", DONE=repo.root / "done").items(): monkeypatch.setattr(run, k, v)
    monkeypatch.setattr(run, "queue_brief", lambda f, text: f.write_text(text))
    late = repo.commit("h.py", "x = 1\n"); f = repo.root / "done/rv-a-1-rq.md"
    f.write_text(f"cwd: {repo.path}\nlane: any\ncommit: {late}\nIndependent review of commits abc..{late} in this repo.\n")
    assert run.requeue_once({"id": "rv-a-1-rq", "file": f, "cwd": str(repo.path)}, "Provider errors on x; requeued to y.")
    new = repo.root / "queue/rv-a-1-rq-retry.md"
    for rid in (new.stem, "rv-a-1-rq-cont"): assert run.skip_reason(rid, str(repo.path), new.read_text()) is None, rid
    new.rename(repo.root / "done" / new.name); (repo.root / "out" / f"{new.stem}.x.log").write_text("VERDICT: land\n"); assert repo.ready()[0] == "READY"


def test_a_rebased_branch_with_the_same_patch_id_is_not_reviewed_again(repo, monkeypatch):
    for k, v in dict(ROOT=repo.root, OUT=repo.root / "out", QUEUE=repo.root / "queue", TAKEN=repo.root / "taken", DONE=repo.root / "done").items(): monkeypatch.setattr(run, k, v)
    old = repo.g("rev-parse", "lane/a-1-swarm")
    repo.commit("m.txt", "main moved\n", "main")
    repo.g("rebase", "-q", "main", "lane/a-1-swarm"); repo.g("checkout", "-q", "--detach")
    assert repo.g("rev-parse", "lane/a-1-swarm") != old, "the branch tip changed"
    assert run.patch_id(str(repo.path), "main", old) == run.patch_id(str(repo.path), "main", "lane/a-1-swarm")
    assert run.review_patch_seen("a-1", str(repo.path), "lane/a-1-swarm")
    assert not run.queue_branch_review("a-1-rebased", str(repo.path), "lane/a-1-swarm", str(repo.path)), "same patch after rebase queues nothing"
    assert not list((repo.root / "queue").glob("rv-a-1*.md"))
    (repo.root / "LAND_READY.tsv").write_text("repo\tlane/a-1-swarm\t1\tland\tnone\t\tchanged after its review\n")
    made = []
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(repo.path)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    monkeypatch.setattr(ops_loop, "add_brief", lambda rid, text: made.append(rid) or True)
    monkeypatch.setattr(ops_loop.swarm_run, "batched_reviews", lambda: set())
    line = ops_loop.groom_unreviewed({})
    assert made == [] and "rv 0" in line, line


def test_a_continuations_verdict_does_not_make_its_failed_predecessor_ready(repo):
    repo.g("branch", "lane/a-1-cont-swarm", "lane/a-1-swarm")
    tip = repo.commit("c", "cont\n", "lane/a-1-cont-swarm")
    for tid in ("a-1", "a-1-cont"):
        repo.g("worktree", "add", "-q", str(repo.root / "work" / tid), f"lane/{tid}-swarm")
    repo.review("rv-a-1", tip)
    (repo.root / "STATUS.tsv").write_text("12:00Z\tx\ta-1\tfail rc=1\tcommits=1\n12:01Z\tx\ta-1-cont\tok\tcommits=1\n")
    got = {r[8]: r for r in land_ready.rows()}
    assert got["a-1-cont"][5] == "READY", got
    assert got["a-1"][5] == "" and got["a-1"][3] == "none", got


def test_a_fix_first_review_queues_one_fix_brief_and_none_once_landed(repo, monkeypatch):
    repo.review("rv-a-1", repo.g("rev-parse", "lane/a-1-swarm"), "fix first - g is wrong")
    added = []

    def add(bid, text):
        added.append(bid)
        (repo.root / "queue" / f"{bid}.md").write_text(text)
        return True

    monkeypatch.setattr(ops_loop, "add_brief", add)
    monkeypatch.setattr(ops_loop, "DRY", False)
    ops_loop.review_fixes({})
    ops_loop.review_fixes({})
    assert added == ["fx-a-1"]
    (repo.root / "queue" / "fx-a-1.md").unlink()
    repo.g("update-ref", "refs/remotes/origin/main", "lane/a-1-swarm")
    ops_loop.review_fixes({})
    assert added == ["fx-a-1"], "landed on origin/main while local main lags"
