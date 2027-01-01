# merged from test_1047_id_limit.py
"""ids the swarm derives from other ids stay inside cli.py's ID_RE (81 chars, no '--')."""
import subprocess



def test_derived_ids_fit_and_keep_prefix_suffix_and_identity():
    from swarm import cli as sw
    from swarm.core import paths
    fam = "rb-sample-long-project-checkout-res-" + "x" * 60
    for pre, suf in (("rv-", ""), ("rv2-", ""), ("rb-", ""), ("fx-", ""), ("res-", ""),
                     ("", "-cont"), ("", "-retry"), ("", "-rq"), ("", "-again2")):
        rid = paths.fit_id(pre, fam, suf)
        assert not sw.id_err(rid), (pre, suf, len(rid), rid)
        assert rid.startswith(pre) and rid.endswith(suf), (rid, pre, suf)
        assert rid == paths.fit_id(pre, fam, suf)
    a, b = fam[:-1] + "a", fam[:-1] + "b"
    assert paths.fit_id("rv-", a) != paths.fit_id("rv-", b)
    assert paths.fit_id("rv-", "short") == "rv-short"
    pair = paths.fit_parts_id("rb-", "sample-long-project-checkout", "res-fx-sec-sample-long-project-checkout-t122902")
    assert not sw.id_err(pair), pair
    assert pair.endswith("-res-fx-sec-sample-long-project-checkout-t122902"), pair


def test_long_review_ids_generated_and_matched():
    from swarm import cli as sw
    from swarm.core import paths
    fam = "long-branch-family-" + "x" * 70
    rv = paths.fit_id("rv-", fam)
    rv2 = paths.fit_id("rv2-", fam)
    retry = paths.review_retry_id(fam)
    for rid in (rv, rv2, retry):
        assert not sw.id_err(rid), (rid, len(rid))
    assert paths.review_stem_matches(rv, fam) and paths.review_stem_matches(rv2, fam, "rv2-")
    assert paths.review_stem_matches(retry, fam) and paths.review_retry_tail(retry, fam) == "-rq"
    assert any(rv.startswith(s) for s in paths.review_starts(fam))


def test_groom_queues_a_long_branch_review_with_a_legal_id(tmp_path, monkeypatch):
    from swarm.core import settings
    from swarm.core.landing import ready as land_ready
    from swarm import ops_loop
    ENV = ["-c", "user.name=t", "-c", "user.email=t@t"]
    r, root = tmp_path / "repo", tmp_path / "swarm"; r.mkdir()
    for d in ("done", "queue", "queue-merged", "taken", "out", "work"): (root / d).mkdir(parents=True)
    g = lambda *a: subprocess.run(["git", "-C", str(r), *ENV, *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q", "-b", "main"); g("commit", "-q", "--allow-empty", "-m", "start")
    tid = "a-very-long-branch-family-" + "x" * 70
    (r / "f").write_text("1\n"); g("add", "f"); g("commit", "-qm", "f"); g("branch", f"lane/{tid}-swarm")
    g("checkout", "-q", f"lane/{tid}-swarm")
    (r / "g").write_text("new\n"); g("add", "g"); g("commit", "-qm", "g"); tip = g("rev-parse", "HEAD")
    g("checkout", "-q", "main")
    for m in (land_ready, ops_loop): monkeypatch.setattr(m, "ROOT", root)
    monkeypatch.setattr(land_ready, "LANDED_F", root / "landed.txt"); monkeypatch.setattr(land_ready, "LANDED", set())
    (root / "STATUS.tsv").write_text(f"12:00Z\tx\t{tid}\tok\tcommits=1\t2026-12-23T12:00Z\n")
    rows = land_ready.rows([str(r)])
    (root / "LAND_READY.tsv").write_text("".join("\t".join(x[:7]) + "\n" for x in rows if x[1] == f"lane/{tid}-swarm"))
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(r)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    monkeypatch.setattr(ops_loop.swarm_run, "batched_reviews", lambda: set())
    made = []
    monkeypatch.setattr(ops_loop, "add_brief", lambda rid, text: made.append(rid) or True)
    ops_loop.groom_unreviewed({})
    from swarm import cli as sw
    assert made and not sw.id_err(made[0]), made
    assert made[0].startswith("rv-") and len(made[0]) <= 81, made

# merged from test_953_rvid_collision.py
"""automatic review ids stay free (same-repo missing worktree) and collisions never wake an automatic submitter."""
import importlib.machinery
import importlib.util
import pathlib

from conftest import git, lane, mkrepo



def _ns(f, tid):
    import argparse
    return argparse.Namespace(file=str(f), id=tid, repo=None, task=None, lane=None, where=None,
                              run=None, model=None, by=None, replace=None, priority=None)


def test_a_review_with_a_gone_worktree_is_not_a_cross_repo_collision(swarm_stack, tmp_path):
    from swarm import cli as sw
    st = swarm_stack({"free": lane()})
    sw.ROOT = st.root
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/jobx-swarm")
    (repo / "a.txt").write_text("change\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "change")
    tip = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    (st.root / "done" / "jobx.md").write_text(f"cwd: {repo}\nlane: free\nby: alice\nBuild the change.\n")
    gone = st.root / "work" / "rv-jobx"
    f = tmp_path / "rv-jobx.md"
    f.write_text(f"cwd: {gone}\nlane: free\nrepo: {repo}\ncommit: {tip}\nIndependent review of commits main..HEAD in this repo.\n")
    sw.cmd_add(_ns(f, "rv-jobx"))
    assert (st.root / "queue" / "rv-jobx.md").exists(), "the same repo's finished build must not capture its review namespace"


def _flat_cli(name):
    loader = importlib.machinery.SourceFileLoader(name, str(pathlib.Path(__file__).resolve().parents[1] / "src/swarm/cli.py"))
    flat = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(flat)
    return flat


def test_a_collision_bounce_from_an_automatic_sender_goes_to_audit(tmp_path, monkeypatch):
    import swarm.core.notify as notify
    from swarm.core.config import site
    flat = _flat_cli("swarm_flat953c")
    (tmp_path / "queue").mkdir()
    monkeypatch.setattr(flat, "submitter_for", lambda tid, text="": "alice")
    monkeypatch.setattr(flat, "brief_note", lambda *a, **k: None)
    monkeypatch.setattr(notify, "mailboxes", lambda: {"alice", site("audit")})
    for env_name in (*notify.SESSION_ENVS, "TMUX"): monkeypatch.delenv(env_name, raising=False)
    posts = []
    errs = ["review id rv-jobx collides with jobx held in done (cwd /r1, by alice); rename it or review that job in its repo"]
    post = lambda summary, key, **kw: posts.append((kw["to"], kw["to"] == site("audit")))
    flat.bounce("rv-jobx", errs, "by: groom:alice\ncwd: /x\n", root=tmp_path, post=post)
    flat.bounce("rv-jobx", errs, "by: merge_train:alice\ncwd: /x\n", root=tmp_path, post=post)
    assert posts and all(is_audit for _, is_audit in posts), posts
    posts.clear()
    flat.bounce("rv-jobx", errs, "by: alice\ncwd: /x\n", root=tmp_path, post=post)
    assert posts == [("alice", False)], posts


def test_groom_picks_a_free_rv_id_when_the_first_is_already_queued(tmp_path, monkeypatch):
    from swarm.core import settings
    from swarm.core.landing import ready as land_ready
    from swarm import ops_loop
    ENV = ["-c", "user.name=t", "-c", "user.email=t@t"]
    import subprocess
    r, root = tmp_path / "repo", tmp_path / "swarm"; r.mkdir()
    for d in ("done", "queue", "queue-merged", "taken", "out", "work"): (root / d).mkdir(parents=True)
    g = lambda *a: subprocess.run(["git", "-C", str(r), *ENV, *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q", "-b", "main"); g("commit", "-q", "--allow-empty", "-m", "start")
    (r / "f").write_text("1\n"); g("add", "f"); g("commit", "-qm", "f"); g("branch", "lane/a-1-swarm")
    g("checkout", "-q", "lane/a-1-swarm")
    (r / "g").write_text("new\n"); g("add", "g"); g("commit", "-qm", "g"); tip = g("rev-parse", "HEAD")
    g("checkout", "-q", "main")
    for m in (land_ready, ops_loop): monkeypatch.setattr(m, "ROOT", root)
    monkeypatch.setattr(land_ready, "LANDED_F", root / "landed.txt"); monkeypatch.setattr(land_ready, "LANDED", set())
    (root / "done" / "rv-a-1.md").write_text(f"cwd: {r}\nlane: any\ncommit: {tip}\nReview.\n")
    (root / "out" / "rv-a-1.x.log").write_text("VERDICT: land\n")
    (root / "STATUS.tsv").write_text("12:00Z\tx\ta-1\tok\tcommits=1\t2026-12-23T12:00Z\n")
    # a later change, with the first review id still live in queue (not done)
    g("checkout", "-q", "lane/a-1-swarm")
    (r / "g").write_text("changed\n"); g("add", "g"); g("commit", "-qm", "g2")
    g("checkout", "-q", "main")
    (root / "queue" / "rv-a-1.md").write_text((root / "done" / "rv-a-1.md").read_text())
    rows = land_ready.rows([str(r)])
    (root / "LAND_READY.tsv").write_text("".join("\t".join(x[:7]) + "\n" for x in rows if x[1] == "lane/a-1-swarm"))
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(r)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    monkeypatch.setattr(ops_loop.swarm_run, "batched_reviews", lambda: set())
    made = []
    monkeypatch.setattr(ops_loop, "add_brief", lambda rid, text: made.append(rid) or True)
    ops_loop.groom_unreviewed({})
    assert made and made[0] != "rv-a-1" and made[0].startswith("rv-a-1-rq"), made


def test_groom_does_not_queue_a_review_retry_whose_id_collides_across_repos(tmp_path, monkeypatch):
    """a retry id that would collide with a done job in another repo is reported, not re-queued."""
    from swarm.core.landing import ready as land_ready
    from swarm import ops_loop
    ENV = ["-c", "user.name=t", "-c", "user.email=t@t"]
    import subprocess
    r, other, root = tmp_path / "repo", tmp_path / "other", tmp_path / "swarm"
    r.mkdir(); other.mkdir()
    for d in ("done", "queue", "queue-merged", "taken", "out", "work"): (root / d).mkdir(parents=True)
    g = lambda *a: subprocess.run(["git", "-C", str(r), *ENV, *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q", "-b", "main"); g("commit", "-q", "--allow-empty", "-m", "start")
    (r / "f").write_text("1\n"); g("add", "f"); g("commit", "-qm", "f"); g("branch", "lane/a-1-swarm")
    g("checkout", "-q", "lane/a-1-swarm")
    (r / "g").write_text("new\n"); g("add", "g"); g("commit", "-qm", "g"); tip = g("rev-parse", "HEAD")
    g("checkout", "-q", "main")
    for m in (land_ready, ops_loop): monkeypatch.setattr(m, "ROOT", root)
    monkeypatch.setattr(land_ready, "LANDED_F", root / "landed.txt"); monkeypatch.setattr(land_ready, "LANDED", set())
    (root / "done" / "rv-a-1.md").write_text(f"cwd: {r}\nlane: any\ncommit: {tip}\nReview.\n")
    (root / "out" / "rv-a-1.x.log").write_text("VERDICT: land\n")
    (root / "STATUS.tsv").write_text("12:00Z\tx\ta-1\tok\tcommits=1\t2026-12-23T12:00Z\n")
    # a later change, with the first review id still live in queue (not done)
    g("checkout", "-q", "lane/a-1-swarm")
    (r / "g").write_text("changed\n"); g("add", "g"); g("commit", "-qm", "g2")
    g("checkout", "-q", "main")
    (root / "queue" / "rv-a-1.md").write_text((root / "done" / "rv-a-1.md").read_text())
    rows = land_ready.rows([str(r)])
    (root / "LAND_READY.tsv").write_text("".join("\t".join(x[:7]) + "\n" for x in rows if x[1] == "lane/a-1-swarm"))
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(r)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    monkeypatch.setattr(ops_loop.swarm_run, "batched_reviews", lambda: set())
    (root / "done" / "a-1.md").write_text(f"cwd: {other}\nlane: any\nby: alice\nBuild a-1.\n")
    made = []
    monkeypatch.setattr(ops_loop, "add_brief", lambda rid, text: made.append(rid) or True)
    ops_loop.groom_unreviewed({})
    assert made == [], made


def test_a_long_review_id_gets_a_retry_id_that_still_passes_the_id_rule():
    from swarm import cli as sw
    from swarm.core import state
    fam = "rv-a-branch-that-is-nearly-at-the-limit-" + "x" * 40
    rid = state.review_retry_id(fam)
    assert rid.endswith("-rq") and not sw.id_err(rid), (rid, sw.id_err(rid))
    assert state.review_retry_id("short", 2) == "rv-short-rq-rq"


def test_a_long_review_retry_id_still_matches_its_branch_family(tmp_path):
    from swarm import cli as sw
    from swarm.core import paths
    from swarm.core.landing import ready, restack
    for n in range(75, 79):
        fam = "b" * n
        rid = paths.review_retry_id(fam)
        assert not sw.id_err(rid), (n, rid, sw.id_err(rid))
        assert paths.review_stem_matches(rid, fam), (n, rid)
        assert paths.review_retry_tail(rid, fam), (n, rid)
        if n == 75: assert rid == f"rv-{fam}-rq", rid
        root = tmp_path / str(n)
        for d in ("queue", "out"): (root / d).mkdir(parents=True)
        (root / "queue" / f"{rid}.md").write_text("cwd: /x\nlane: any\nReview.\n")
        (root / "out" / f"{rid}.x.log").write_text("VERDICT: land\n")
        assert ready._asked("rv", fam, root), n
        assert [x[0] for x in ready._verdict_logs("rv", fam, root)] == [f"{rid}.x.log"], n
        assert restack._brief_for_branch(rid, "", f"lane/{fam}-swarm", fam, fam), n


def test_followup_rv_id_on_own_chain_branch_not_colliding(swarm_stack, tmp_path):
    """a follow-up rv-<id>-rq on the job's own chain branch must not collide."""
    from swarm.core.queue import review_id_collision
    st = swarm_stack({"free": lane()})
    sw = st.load("swarm")
    sw.ROOT = st.root
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/x-swarm")
    (repo / "a.txt").write_text("change\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "change")
    tip = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    (st.root / "done" / "x.md").write_text(f"cwd: {repo}\nlane: free\nby: alice\nReview x.\n")
    # rv-x-rq on lane/x-rq-swarm (chain branch) should NOT collide
    result = review_id_collision(st.root, "rv-x-rq", str(repo), str(repo))
    assert result == "", f"Expected no collision on own chain branch, got: {result}"


def test_review_id_does_not_strip_rq_from_real_job_id(swarm_stack, tmp_path):
    """rv-<id> where <id> ends with -rq must target the rq job, not a shorter prefix."""
    from swarm.core.queue import review_id_collision
    st = swarm_stack({"free": lane()})
    sw = st.load("swarm")
    sw.ROOT = st.root
    repo_a = mkrepo(tmp_path / "repo_a")
    repo_b = mkrepo(tmp_path / "repo_b")
    # job "triage" exists in repo_a
    (st.root / "done" / "triage.md").write_text(f"cwd: {repo_a}\nlane: free\nby: alice\nTriage.\n")
    # job "triage-rq" exists in repo_b (different repo) - this is the real target
    (st.root / "done" / "triage-rq.md").write_text(f"cwd: {repo_b}\nlane: free\nby: bob\nTriage rq.\n")
    # reviewing triage-rq in repo_b must not collide with triage in repo_a
    result = review_id_collision(st.root, "rv-triage-rq", str(repo_b), str(repo_b))
    assert result == "", f"Expected no collision with unrelated triage job, got: {result}"
    # same for a follow-up/continuation of that review id
    result_cont = review_id_collision(st.root, "rv-triage-rq-cont", str(repo_b), str(repo_b))
    assert result_cont == "", f"Expected no collision for follow-up review id, got: {result_cont}"
    # but a review whose target really is triage in repo_a should still collide in repo_b
    result2 = review_id_collision(st.root, "rv-triage", str(repo_b), str(repo_b))
    assert "collides with triage" in result2, result2


def test_review_retry_tail_matches_a_family_whose_own_name_ends_in_a_retry_suffix():
    from swarm.core import paths
    for fam in ("job-r2", "job-rq", "job-cont", "job-retry", "job-again2", "job-nodiff"):
        for tail in ("-rq", "-rq-rq", "-rq-retry", "-rq-cont"):
            rid = f"rv-{fam}{tail}"
            assert paths.review_stem_matches(rid, fam), rid
            assert paths.review_retry_tail(rid, fam) == tail, (rid, fam)


def test_review_retry_id_never_emits_a_double_dash_for_a_trailing_dash_family():
    from swarm import cli as sw
    from swarm.core import paths
    rid = paths.review_retry_id("job-")
    assert rid == "rv-job-rq" and "--" not in rid and not sw.id_err(rid), (rid, sw.id_err(rid))
    for fam in ("job-", "a" * 74 + "-bb"):
        rid = paths.review_retry_id(fam)
        assert not sw.id_err(rid), (fam, rid)
        assert paths.review_stem_matches(rid, fam) and paths.review_retry_tail(rid, fam) == "-rq", (fam, rid)


def test_a_landhost_folder_of_the_same_repo_does_not_collide(swarm_stack, tmp_path):
    """The lander reviews from its work/landhost-* folder of the same repo."""
    from swarm import cli as sw
    st = swarm_stack({"free": lane()})
    sw.ROOT = st.root
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/hunt-x-swarm")
    (repo / "a.txt").write_text("change\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "change")
    git(repo, "checkout", "-q", "main")
    (st.root / "done" / "hunt-x.md").write_text(f"cwd: {repo}\nlane: free\nby: alice\nBuild the change.\n")
    landhost = tmp_path / "work" / "landhost-repo"
    landhost.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-q", "-b", "lane/landhost-repo-20261229-swarm", str(landhost), "main")
    f = tmp_path / "rv2-hunt-x.md"
    f.write_text(f"cwd: {landhost}\nlane: free\nIndependent review of branch lane/hunt-x-swarm. Report the verdict.\n")
    sw.cmd_add(_ns(f, "rv2-hunt-x"))
    assert (st.root / "queue" / "rv2-hunt-x.md").exists(), "the lander's own folder must not collide with the job's review namespace"


def test_a_second_review_in_the_same_repo_on_another_checkout_branch_does_not_collide(swarm_stack, tmp_path):
    """Feedback bus 52705/52706: an rv2 of a done job whose branch is in this repo is not a cross-repo collision."""
    from swarm.core.queue import review_id_collision
    st = swarm_stack({"free": lane()})
    repo = mkrepo(tmp_path / "repo")
    tid = "supply-claude-remote-session-skill-scripts-crss-7441e3"
    git(repo, "checkout", "-q", "-b", f"lane/{tid}-swarm")
    (repo / "a.txt").write_text("change\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "change")
    git(repo, "checkout", "-q", "-b", "lane/other-swarm")
    (st.root / "done" / f"{tid}.md").write_text(f"cwd: {repo}\nlane: any\nby: supply\nRun the pass.\n")
    assert review_id_collision(st.root, f"rv2-{tid}", str(repo), str(repo)) == ""


def test_surge_ids_fit_the_id_pattern_for_an_uppercase_repo_path(tmp_path):
    import types
    from swarm import cli as sw
    from swarm.core import queue as Q
    repo = tmp_path / "Waterfront"; repo.mkdir()
    conf = {"repos": {"public": ["Waterfront"], "workspace": str(tmp_path)},
            "fill": {"surge_max": 1, "surge": ["lint"]}, "limits": {"surge_load_per_core": 9999}}
    queued = []
    fm = types.SimpleNamespace(CONF=conf, KIND={"lint": "lint text\n"}, TAIL="\n",
                               surge_kinds=lambda R: ["lint"], fresh=lambda stem, cwd: True,
                               work_exists=lambda k, cwd: True, finished=lambda stem: [], repeat_note=lambda cwd, n: "")
    env = types.SimpleNamespace(
        sw=types.SimpleNamespace(load=lambda: conf), surge_used=lambda R: 0.1, queued_count=lambda supply=True: 0,
        fillmod=lambda: fm, active_surge=lambda cwd: False, surge_done=lambda stem: [],
        loop_due=lambda st, key, outcome=None, now=None: 0, next_surge_id=lambda stem: stem,
        add_brief=lambda tid, text: queued.append(tid) or True, _sweep_pending=lambda *a: None, ROOT=tmp_path)
    out = Q._surge({}, env=env)
    assert queued and all(not sw.id_err(t) for t in queued), (out, queued)
    assert all("waterfront" in t and "Waterfront" not in t for t in queued), queued
