"""A user-facing page change needs rendered proof before auto-merge; it is handed to the repo owner and the queue keeps moving."""
import time

from conftest import git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state

PROOF = ("Rendered proof of the built page (probe.js): 390 light proof/390-light.png, 390 dark proof/390-dark.png, "
         "1280 light proof/1280-light.png, 1280 dark proof/1280-dark.png")


def _train(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    return M, st.root, repo


def _cfg(repo): return land_cfg(repo) | {"visual_proof": {"widths": [390, 1280], "themes": ["light", "dark"]}}


def test_a_page_lands_where_no_proof_is_asked_for(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "pg", [("site/index.html", "<html>new</html>\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/pg-swarm")["state"] == "merged"


def _branch(root, repo, tid, edits):
    make_branch(repo, tid, edits)
    add_worktree(root, repo, tid)
    ready(root, tid)


def test_page_without_proof_waits_for_owner_and_other_diff_lands(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    (root / "done" / "pg.md").write_text(f"cwd: {repo}\nlane: any\nUpdate the landing page. Only 390 light shown: proof/390-light.png\n")
    _branch(root, repo, "pg", [("site/index.html", "<html>new</html>\n")])
    _branch(root, repo, "ft", [("feature.txt", "feature\n")])
    out = M.run_tick(root=root, cfg=_cfg(repo), now=time.time())
    st = train_state(root, "lane/pg-swarm")
    assert st["state"] == "visual-proof", st
    assert "missing 390 dark, 1280 light, 1280 dark" in st["note"], st
    assert "handed to repo owner" in out and "rendered proof missing" in out, out
    assert not (repo / "site" / "index.html").exists(), "page without proof must not auto-merge"
    assert train_state(root, "lane/ft-swarm")["state"] == "merged"
    assert (repo / "feature.txt").read_text() == "feature\n", "queue must not starve behind the proof gate"


def test_page_with_rendered_proof_in_job_lands(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    (root / "done" / "pgp.md").write_text(f"cwd: {repo}\nlane: any\nUpdate the landing page.\n{PROOF}\n")
    _branch(root, repo, "pgp", [("site/index.html", "<html>new</html>\n")])
    M.run_tick(root=root, cfg=_cfg(repo), now=time.time())
    assert train_state(root, "lane/pgp-swarm")["state"] == "merged"
    assert (repo / "site" / "index.html").read_text() == "<html>new</html>\n"


def test_page_with_rendered_proof_in_pr_body_lands(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path)
    from swarm.core.landing import branch as B
    monkeypatch.setattr(B, "_pr_body", lambda r, b: PROOF)
    _branch(root, repo, "prp", [("site/app.jsx", "const App = () => null\n")])
    M.run_tick(root=root, cfg=_cfg(repo), now=time.time())
    assert train_state(root, "lane/prp-swarm")["state"] == "merged"
    assert (repo / "site" / "app.jsx").exists()
