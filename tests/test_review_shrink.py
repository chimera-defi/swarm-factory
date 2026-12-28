"""Docs-only reviews skipped, tiny code reviews shrunk, 25% holdout, config switch, landing accepts skipped branches."""
import json, pathlib

import pytest

from conftest import git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch

NON_HOLDOUT, HOLDOUT = "fx-doc-t0", "fx-doc-t2"


def _runner(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    return run, st.root, mkrepo(tmp_path / "repo")


def _case(run, root, repo, tid, files, two=False, shrink=True, monkeypatch=None):
    cfgp = pathlib.Path(__import__("os").environ["SWARM_ROUTING"])
    cfg = json.loads(cfgp.read_text()); cfg["review"] = {"count": 2 if two else 1, "shrink_low_risk": shrink, "sensitive": ["PRIVACY_MARKERS", r"core/privacy\.py$"]}
    cfgp.write_text(json.dumps(cfg))
    base = git(repo, "rev-parse", "main").strip()
    for p in (root / "queue").glob("*.md"): p.unlink()
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "-q", f"lane/{tid}-swarm", check=False)
    br = make_branch(repo, tid, files)
    git(repo, "checkout", "-q", br)
    run.queue_branch_review(tid, str(repo), br, str(repo))
    return br, base


def test_docs_only_skips_review_but_protected_docs_and_sensitive_docs_do_not(swarm_stack, tmp_path):
    run, root, repo = _runner(swarm_stack, tmp_path)
    br, base = _case(run, root, repo, NON_HOLDOUT, [("docs/guide.md", "how to use it\n")])
    assert not list((root / "queue").glob("*.md")), "docs-only prose needs no review"
    assert not run.reviewable_diff(str(repo), base, br, NON_HOLDOUT)
    for name in ("AGENTS.md", "CLAUDE.md", "rules/r.md", "prompts/p.md", "prompt.md", "rules.md", "frames.json", "config/x.md"):
        _case(run, root, repo, NON_HOLDOUT, [(name, "rule text\n")])
        assert (root / "queue" / f"rv-{NON_HOLDOUT}.md").exists(), name
    _case(run, root, repo, NON_HOLDOUT, [("docs/code.md", "def example(): pass\n")])
    assert (root / "queue" / f"rv-{NON_HOLDOUT}.md").exists()
    _case(run, root, repo, NON_HOLDOUT, [("docs/n.md", "export the PRIVACY_MARKERS list\n")])
    assert (root / "queue" / f"rv-{NON_HOLDOUT}.md").exists(), "sensitive docs keep their review"


def test_txt_config_at_root_is_not_docs_only_but_docs_dir_txt_is(swarm_stack, tmp_path):
    run, root, repo = _runner(swarm_stack, tmp_path)
    for name in ("requirements.txt", "constraints.txt", "CMakeLists.txt", "feat.txt"):
        _case(run, root, repo, NON_HOLDOUT, [(name, "dep\n")])
        assert (root / "queue" / f"rv-{NON_HOLDOUT}.md").exists(), name
    _case(run, root, repo, NON_HOLDOUT, [("docs/notes.txt", "prose\n")])
    assert not list((root / "queue").glob("*.md")), "a .txt in a docs dir is prose"


def test_tiny_code_keeps_one_fast_review_and_never_a_second(swarm_stack, tmp_path):
    run, root, repo = _runner(swarm_stack, tmp_path)
    _case(run, root, repo, NON_HOLDOUT, [("n.py", "n = 1\n")], two=True)
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == [f"rv-{NON_HOLDOUT}.md"]
    assert "speed: fast\n" in (root / "queue" / f"rv-{NON_HOLDOUT}.md").read_text()
    big = "".join(f"v{i} = {i}\n" for i in range(20))
    _case(run, root, repo, NON_HOLDOUT, [("big.py", big)], two=True)
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == sorted((f"rv-{NON_HOLDOUT}.md", f"rv2-{NON_HOLDOUT}.md"))
    assert "speed: fast\n" not in (root / "queue" / f"rv-{NON_HOLDOUT}.md").read_text()
    _case(run, root, repo, NON_HOLDOUT, [("src/swarm/core/privacy.py", "x = 1\n")], two=True)
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == sorted((f"rv-{NON_HOLDOUT}.md", f"rv2-{NON_HOLDOUT}.md"))
    assert "speed: fast\n" not in (root / "queue" / f"rv-{NON_HOLDOUT}.md").read_text()


@pytest.mark.parametrize("salts", [{}, {"review": ":alternate"}])
def test_shrink_uses_the_complement_of_the_review_holdout(monkeypatch, salts):
    from swarm.core import config, prompt, reviews, settings

    monkeypatch.setattr(config, "review_shrink", lambda: True)
    monkeypatch.setattr(prompt, "conf", lambda: {"salts": salts})
    share = settings.get("review.holdout")
    jobs = [f"example-{i}" for i in range(40)]
    held = {job for job in jobs if prompt.trial_arm(job, "review", share)}
    assert 0 < len(held) < len(jobs)
    assert {job for job in jobs if reviews._shrink_arm(job)} == set(jobs) - held


def test_holdout_and_config_switch_keep_todays_review(swarm_stack, tmp_path):
    run, root, repo = _runner(swarm_stack, tmp_path)
    _case(run, root, repo, HOLDOUT, [("docs/guide.md", "prose\n")])
    assert (root / "queue" / f"rv-{HOLDOUT}.md").exists(), "holdout keeps the docs review"
    _case(run, root, repo, HOLDOUT, [("n.py", "n = 1\n")], two=True)
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == sorted((f"rv-{HOLDOUT}.md", f"rv2-{HOLDOUT}.md"))
    assert "speed: fast\n" not in (root / "queue" / f"rv-{HOLDOUT}.md").read_text()
    _case(run, root, repo, NON_HOLDOUT, [("docs/guide.md", "prose\n")], shrink=False)
    assert (root / "queue" / f"rv-{NON_HOLDOUT}.md").exists(), "config switch off: docs reviewed"
    _case(run, root, repo, NON_HOLDOUT, [("n.py", "n = 1\n")], two=True, shrink=False)
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == sorted((f"rv-{NON_HOLDOUT}.md", f"rv2-{NON_HOLDOUT}.md"))


def test_skipped_docs_branch_lands_like_a_report_only_one(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"plain": lane()}, review={"shrink_low_risk": True})
    from swarm.core.landing import train as M
    from swarm.core.landing import ready as LR
    from swarm import ops_loop
    from swarm.app import runner
    run = runner()
    root = point_root(st.root, M, LR, ops_loop, run)
    repo = mkrepo(tmp_path / "repo")
    br = make_branch(repo, NON_HOLDOUT, [("docs/guide.md", "prose doc\n")])
    wt = add_worktree(root, repo, NON_HOLDOUT)
    base = git(repo, "rev-parse", "main").strip()
    (root / "STATUS.tsv").write_text(f"12:00Z\tplain\t{NON_HOLDOUT}\tok\tcommits=1\t2026-12-23T12:00Z\n")
    row = next(r for r in LR.rows([str(repo)]) if r[1] == br)
    assert row[5] == "READY", row
    run.receipt({"id": NON_HOLDOUT, "opts": {}}, (str(repo), str(wt), br, base), None)
    assert not list((root / "queue").glob("rv-*.md")), "execute.receipt queues no review"
    (root / "LAND_READY.tsv").write_text("".join("\t".join(x[:7]) + "\n" for x in LR.rows([str(repo)])))
    made = []
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(repo)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    monkeypatch.setattr(ops_loop, "add_brief", lambda rid, text: made.append(rid) or True)
    monkeypatch.setattr(ops_loop.swarm_run, "batched_reviews", lambda: set())
    ops_loop.groom_unreviewed({})
    assert made == [], "state.groom_unreviewed queues no review for skipped docs"
    M.run_tick(root=root, cfg=land_cfg(repo), now=__import__("time").time())
    assert (repo / "docs" / "guide.md").read_text() == "prose doc\n", "reasonable docs change lands unreviewed"
