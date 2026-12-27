"""The train merges what was reviewed: a branch that got other changes after its review is not ready and is reviewed again."""
import os, subprocess

import pytest

from swarm.core import settings
from swarm.core.landing import ready as land_ready
from swarm import ops_loop
from swarm.app import runner
run = runner()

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


def test_ready_rechecks_main_and_queues_one_rebase(repo):
    assert repo.ready()[0] == "READY"
    repo.commit("g", "main moved\n", "main")
    assert repo.ready()[0] == "CONFLICT"
    job, = (repo.root / "queue").glob("*.md")
    assert job.name == "rb-repo-a-1.md" and "lane/a-1-swarm" in job.read_text()
    job.rename(repo.root / "done" / job.name)
    assert repo.ready()[0] == "CONFLICT"
    assert not list((repo.root / "queue").iterdir())
    repo.g("checkout", "-q", "main")
    repo.g("revert", "--no-edit", "HEAD")
    assert repo.ready()[0] == "READY"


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


def test_a_review_without_a_commit_counts_while_the_branch_is_unchanged(repo):
    (repo.root / "done/rv-a-1.md").write_text("cwd: /x\nlane: any\nReview.\n"); assert repo.ready() == ("READY", "")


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


def test_a_branch_made_by_hand_gets_a_second_review_when_it_moved(repo, monkeypatch):
    for k, v in dict(ROOT=repo.root, OUT=repo.root / "out", QUEUE=repo.root / "queue", TAKEN=repo.root / "taken", DONE=repo.root / "done").items(): monkeypatch.setattr(run, k, v)
    repo.g("branch", "pair-x", "lane/a-1-swarm"); old = repo.commit("p.py", "p = 1\n", "pair-x"); repo.review("rv-pair-x", old, "drop - bad")
    skip = lambda sha: run.skip_reason("rv2-pair-x", str(repo.path), f"cwd: {repo.path}\nlane: any\nSecond pass on branch pair-x (head {sha}).\n")
    assert run.reviewed_branch("rv2-pair-x", str(repo.path)) == "pair-x"
    assert skip(old) == "review verdict already exists", "the reviewed head is not reviewed twice"
    new = repo.commit("p.py", "p = 2\n", "pair-x"); assert skip(new) is None, "the verdict is on the older head"
    (repo.root / "done/rv-pair-x.md").write_text(f"cwd: {repo.path}\nlane: any\nReview.\n")   # the first review named its commit only in its verdict
    with open(repo.root / "STATUS.tsv", "a") as fh: fh.write(f"12:05Z\tx\trv-pair-x\treviewed\tfix {old} bad\t9s\trv-pair-x.x.log\t2026-12-23T12:05Z\n")
    header = lambda sha: run.skip_reason("rv2-pair-x", str(repo.path), "Second pass.\n", commit=sha)
    assert header(old) == "review verdict already exists" and header(new) is None, "the commit in the brief's header counts"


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

def test_a_scratch_repo_under_local_state_is_not_ready(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "swarm"
    for d in ("done", "queue", "queue-merged", "taken", "out", "work"): (root / d).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    def make(repo, tid):
        repo.mkdir(parents=True)
        g = lambda *a: subprocess.run(["git", "-C", str(repo), *ENV, *a], capture_output=True, text=True, check=True).stdout.strip()
        g("init", "-q", "-b", "main"); g("commit", "-q", "--allow-empty", "-m", "start")
        g("checkout", "-q", "-b", f"lane/{tid}-swarm"); (repo / "f.txt").write_text("x\n"); g("add", "f.txt"); g("commit", "-qm", "work"); g("checkout", "-q", "main")
        return repo
    make(home / ".local/state/self-improve/scan/x.d", "a-1")
    make(tmp_path / "normal", "b-1")
    for tid, repo in (("a-1", home / ".local/state/self-improve/scan/x.d"), ("b-1", tmp_path / "normal")):
        subprocess.run(["git", "-C", str(repo), *ENV, "worktree", "add", "-q", str(root / "work" / tid), f"lane/{tid}-swarm"], check=True)
        (root / "out" / f"rv-{tid}.x.log").write_text("VERDICT: land\n")
    (root / "STATUS.tsv").write_text("12:00Z\tx\ta-1\tok\tcommits=1\t2026-12-23T12:00Z\n12:00Z\tx\tb-1\tok\tcommits=1\t2026-12-23T12:00Z\n")
    for m in (land_ready, ops_loop): monkeypatch.setattr(m, "ROOT", root)
    monkeypatch.setattr(land_ready, "LANDED_F", root / "landed.txt"); monkeypatch.setattr(land_ready, "LANDED", set())
    got = {(x[1], x[5], x[7]) for x in land_ready.rows([])}
    assert ("lane/b-1-swarm", "READY", str(tmp_path / "normal")) in got
    assert not [x for x in got if ".local/state" in x[2]], got


def test_a_sensitive_change_waits_for_the_adversarial_review(repo, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "review.sensitive", ([r"privacy\.py$"], ""))
    (repo.path / "src/swarm/core").mkdir(parents=True)
    late = repo.commit("src/swarm/core/privacy.py", "PRIVACY_MARKERS = ()\n")
    repo.review("rv-a-1-rq", late)
    assert repo.ready() == ("", land_ready.ADVERSARIAL_WAIT), "one land verdict is not enough on a check diff"
    repo.review("rv2-a-1", late, "drop - lets a key through")
    assert repo.ready()[0] == "", "an adversarial drop holds the land"
    repo.review("rv2-a-1", late, "land")
    assert repo.ready() == ("READY", ""), "land once the adversarial review says land"


def test_an_adversarial_wait_queues_the_missing_round_and_never_an_unowned_repo(repo, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "review.sensitive", ([r"privacy\.py$"], ""))
    br = "lane/a-1-swarm"
    shell = repo.commit("shell.py", "cmd = 'export GIT_INDEX_FILE=/tmp/x.idx'\n")
    mb = repo.g("merge-base", "main", br)
    assert not run.sensitive_diff(str(repo.path), mb, br), "no configured word or path in it"
    repo.review("rv-a-1-rq", shell)
    repo.review("rv2-a-1", shell, "land")
    assert repo.ready() == ("READY", ""), "the shell export diff is not held for rv2"
    (repo.path / "src/swarm/core").mkdir(parents=True)
    late = repo.commit("src/swarm/core/privacy.py", "PRIVACY_MARKERS = ()\n")
    repo.review("rv-a-1-rq-rq", late)
    assert repo.ready() == ("", land_ready.ADVERSARIAL_WAIT)
    (repo.root / "LAND_READY.tsv").write_text("repo\tlane/a-1-swarm\t1\tland\tnone\t\twaits for its adversarial review\n")
    for k, v in dict(ROOT=repo.root, OUT=repo.root / "out", QUEUE=repo.root / "queue", TAKEN=repo.root / "taken", DONE=repo.root / "done", WORK=repo.root / "work").items():
        monkeypatch.setattr(run, k, v)
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(repo.path)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    ops_loop.groom_unreviewed({})
    q = repo.root / "queue"
    assert [p.name for p in q.glob("*.md")] == ["rv2-a-1-rq-rq.md"]
    body = (q / "rv2-a-1-rq-rq.md").read_text()
    assert "Adversarial review" in body and f"commit: {late}" in body
    (q / "rv2-a-1-rq-rq.md").unlink()
    monkeypatch.setattr(land_ready.config, "unowned", lambda: {"repo"})
    ops_loop.groom_unreviewed({})
    assert not list(q.glob("*.md"))


def test_an_adversarial_wait_does_not_duplicate_a_live_same_tip_rv2(repo, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "review.sensitive", ([r"privacy\.py$"], ""))
    br = "lane/a-1-swarm"
    (repo.path / "src/swarm/core").mkdir(parents=True)
    late = repo.commit("src/swarm/core/privacy.py", "PRIVACY_MARKERS = ()\n")
    repo.review("rv-a-1-rq-rq", late)
    (repo.root / "LAND_READY.tsv").write_text("repo\tlane/a-1-swarm\t1\tland\tnone\t\twaits for its adversarial review\n")
    for k, v in dict(ROOT=repo.root, OUT=repo.root / "out", QUEUE=repo.root / "queue", TAKEN=repo.root / "taken", DONE=repo.root / "done", WORK=repo.root / "work").items():
        monkeypatch.setattr(run, k, v)
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(repo.path)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    ops_loop.groom_unreviewed({})
    q = repo.root / "queue"
    assert [p.name for p in q.glob("*.md")] == ["rv2-a-1-rq-rq.md"]
    (q / "rv2-a-1-rq-rq.md").rename(q / "rv2-a-1.md")
    ops_loop.groom_unreviewed({})
    assert [p.name for p in q.glob("*.md")] == ["rv2-a-1.md"], "the live same-tip rv2 is not duplicated"


def _wire(repo, monkeypatch):
    for k, v in dict(ROOT=repo.root, OUT=repo.root / "out", QUEUE=repo.root / "queue", TAKEN=repo.root / "taken", DONE=repo.root / "done").items(): monkeypatch.setattr(run, k, v)


def test_review_sha_reads_at_and_range_ends():
    sha = "0123456789abcdef0123456789abcdef01234567"
    for text in (f"Review lane/a-1-swarm at {sha}.", f"Review commits abc1234..{sha} only"):
        assert run.review_sha(text) == sha, text
    assert run.review_sha("look at the code; commits abc1234..HEAD") == ""


def test_a_verdict_older_than_the_tip_does_not_cover_it_when_no_commit_is_named(repo):
    (repo.root / "done/rv-a-1.md").write_text("cwd: /x\nlane: any\nReview.\n")
    os.utime(repo.root / "out/rv-a-1.x.log", (1, 1))
    assert repo.ready() == ("", land_ready.CHANGED)
    (repo.root / "done/rv-a-1-cont.md").write_text("cwd: /x\nlane: any\nContinue.\n"); (repo.root / "out/rv-a-1-cont.x.log").write_text("VERDICT: land\n")
    assert repo.ready() == ("READY", ""), "a later verdict, written after the tip, covers it"


def test_the_runner_records_the_tip_it_starts_a_review_on(repo, monkeypatch):
    _wire(repo, monkeypatch); monkeypatch.setattr(run, "_task_open", lambda *a: None)
    brief = "Review the branch of this worktree.\n"
    (repo.root / "done/rv-a-1.md").write_text(f"cwd: {repo.path}\nlane: any\n{brief}")
    repo.g("checkout", "-q", "lane/a-1-swarm")
    run._launch("x", {"id": "rv-a-1", "cwd": str(repo.path), "brief": brief, "opts": {}})
    repo.g("checkout", "-q", "--detach"); run.note("x", "rv-a-1", "reviewed")
    assert repo.ready() == ("READY", "")
    repo.commit("h", "not reviewed\n")
    assert repo.ready() == ("", land_ready.CHANGED)


def _no_checkout_land(repo, monkeypatch, name, text):
    _wire(repo, monkeypatch); monkeypatch.setitem(run.pools.R, "lanes", {"hs": {"tool": "hamster", "privacy": "public"}})
    tip = repo.commit(name, text); brief = f"cwd: {repo.path}\nlane: any\ncommit: {tip}\nReview.\n"
    f = repo.root / "taken/rv-a-1.md"; f.write_text(brief)
    (repo.root / "done/rv-a-1.md").write_text(brief)
    (repo.root / "out/rv-a-1.x.log").unlink()
    (repo.root / "out/rv-a-1.hs.log").write_text("VERDICT: land\n")
    monkeypatch.setattr(run, "queue_brief", lambda p, t: p.write_text(t))
    run.report_review({"id": "rv-a-1", "cwd": str(repo.path), "file": f, "brief": "Review.\n", "opts": {"commit": tip}}, "rv-a-1.hs.log")
    return repo.root / "queue/rv-a-1-retry.md"


def test_a_land_from_a_lane_without_checkout_does_not_land_code(repo, monkeypatch):
    retry = _no_checkout_land(repo, monkeypatch, "h.py", "x = 1\n")
    assert repo.ready()[0] == ""
    assert "lane with a checkout" in retry.read_text() and "lane: any" in retry.read_text()


def test_a_land_from_a_lane_without_checkout_lands_docs(repo, monkeypatch):
    repo.g("branch", "-f", "lane/a-1-swarm", "main")
    retry = _no_checkout_land(repo, monkeypatch, "NOTES.md", "note\n")
    assert land_ready.verdict("rv", "a-1", repo.root) == "land" and not retry.exists()


def test_the_requeued_review_says_why_it_waits_when_no_lane_has_a_checkout(repo, monkeypatch):
    retry = _no_checkout_land(repo, monkeypatch, "h.py", "x = 1\n")
    body = retry.read_text(); monkeypatch.setitem(run.pools.LANES, "hs", ("m", "p", False, 1)); monkeypatch.setitem(run.pools.cap, "hs", 1)
    assert run.lane_refuses_brief("hs", "rv-a-1-retry", "any", str(repo.path), body, {}, True, 1, 60) == "needs a lane with a checkout"


def test_a_sensitive_branch_waiting_for_its_adversarial_review_gets_one_queued(repo, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "review.sensitive", ([r"privacy\.py$"], ""))
    (repo.path / "src/swarm/core").mkdir(parents=True)
    late = repo.commit("src/swarm/core/privacy.py", "PRIVACY_MARKERS = ()\n")
    repo.review("rv-a-1-rq", late)
    assert repo.ready() == ("", land_ready.ADVERSARIAL_WAIT)
    (repo.root / "LAND_READY.tsv").write_text("repo\tlane/a-1-swarm\t1\tland\tnone\t\twaits for its adversarial review\n")
    queued = []
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(repo.path)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    monkeypatch.setattr(ops_loop.swarm_run, "batched_reviews", lambda: set())
    monkeypatch.setattr(ops_loop.swarm_run, "queue_review", lambda tid, path, br, mb, by="", repo="": queued.append((tid, br)) or True)
    line = ops_loop.groom_unreviewed({})
    assert queued == [("a-1-rq", "lane/a-1-swarm")], (queued, line)
