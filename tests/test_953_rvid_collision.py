"""ASKS 953: automatic review ids stay free (same-repo missing worktree) and collisions never wake an automatic submitter."""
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
