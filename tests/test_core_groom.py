"""Groom: folding queued briefs never loses one and never changes who or where it runs."""
import os
import time

from conftest import git, mkrepo, point_root


def _setup(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    monkeypatch.setenv("SWARM_COPY_ACTS", "1")   # the publish runs `swarm add` on the temp root
    st = swarm_stack({"plain": lane()})
    import ops_loop  # noqa: F401 (wires the groom)
    from swarm.core import groom
    from swarm.core.landing import batch
    (st.root / "queue-merged").mkdir()
    return groom, batch, st.root, mkrepo(tmp_path / "repo")


def _brief(root, tid, cwd, body=None, lane="any", by="alice"):
    body = body or f"Fix {tid}; REPORT: result."
    p = root / "queue" / f"{tid}.md"
    p.write_text(f"cwd: {cwd}\nlane: {lane}\nby: {by}\n{body}\n")
    os.utime(p, (time.time() - 120,) * 2)
    return p


def _queued(root):
    return sorted(p.stem for p in (root / "queue").glob("*.md"))


def test_small_briefs_fold_only_when_owner_cwd_lane_and_branch_allow(swarm_stack, tmp_path, monkeypatch):
    groom, _, root, repo = _setup(swarm_stack, tmp_path, monkeypatch)
    other = tmp_path / "wt2"
    git(repo, "worktree", "add", "-q", "--detach", str(other), "main")
    git(repo, "branch", "lane/sw-held-swarm", "main")   # earlier work under this id
    git(repo, "checkout", "-q", "lane/sw-held-swarm")
    (repo / "e").write_text("e")
    git(repo, "add", "e")
    git(repo, "commit", "-qm", "earlier")
    git(repo, "checkout", "-q", "main")
    for tid in ("sw-a", "sw-b", "sw-held"):
        _brief(root, tid, repo)
    _brief(root, "sw-pinned", repo, lane="plain")
    _brief(root, "sw-bob", repo, by="bob")
    _brief(root, "sw-there", other)
    groom.groom(root, False, {})
    got = _queued(root)
    carrier = [t for t in got if t.startswith("merged-sw-")]
    assert got == sorted(carrier + ["sw-bob", "sw-held", "sw-pinned", "sw-there"]) and len(carrier) == 1
    text = (root / "queue" / f"{carrier[0]}.md").read_text()
    assert ". sw-a" in text and ". sw-b" in text


def test_a_failed_fold_puts_the_briefs_back(swarm_stack, tmp_path, monkeypatch):
    groom, batch, root, repo = _setup(swarm_stack, tmp_path, monkeypatch)
    _brief(root, "sw-a", repo)
    _brief(root, "sw-b", repo)

    def boom(*a):
        raise RuntimeError("disk full")

    monkeypatch.setattr(batch, "_add", boom)
    groom.groom(root, False, {})
    assert _queued(root) == ["sw-a", "sw-b"]


def test_resolve_briefs_are_dropped_only_with_landing_proof_and_unmerge_restores(swarm_stack, tmp_path, monkeypatch):
    groom, _, root, repo = _setup(swarm_stack, tmp_path, monkeypatch)
    for n in ("a1", "a2", "a3", "m"):
        git(repo, "checkout", "-qb", f"lane/{n}-swarm", "main")
        (repo / f"{n}.txt").write_text(n)
        git(repo, "add", f"{n}.txt")
        git(repo, "commit", "-qm", n)
        git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "land m", "lane/m-swarm")
    for n in ("a1", "a2", "a3", "m", "gone"):
        _brief(root, f"rb-repo-{n}", repo, f"resolve conflicts of lane/{n}-swarm onto main, keep both intents, run the repo's tests\n"
                                          f"On your worktree rebase lane/{n}-swarm onto main.")
    flags = []
    groom.groom(root, False, {}, flag=flags.append)
    batch = [t for t in _queued(root) if t.startswith("rbb-")]
    assert _queued(root) == batch and len(batch) == 1
    assert [p.stem for p in (root / "done").glob("*.md")] == ["rb-repo-m"], "a vanished branch is not proof"
    assert any("lane/gone-swarm" in f for f in flags)
    bid = batch[0]
    (root / "queue" / f"{bid}.md").rename(root / "taken" / f"{bid}.md")
    assert groom.unmerge(root, bid).startswith("refused")
    (root / "taken" / f"{bid}.md").rename(root / "queue" / f"{bid}.md")
    assert groom.unmerge(root, bid).startswith("unmerged")
    assert _queued(root) == [f"rb-repo-{n}" for n in ("a1", "a2", "a3", "gone")]
