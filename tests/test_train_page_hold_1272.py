"""A repo in landing.page_hold keeps visible-page branches for its owner; other branches still proceed."""
import time

from conftest import git, lane, mkrepo, point_root
from fixtures_land import add_worktree, make_branch, ready, train_state


def _train(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    return M, st.root, repo


def _branch(root, repo, tid, edits):
    make_branch(repo, tid, edits)
    add_worktree(root, repo, tid)
    ready(root, tid)


def test_page_hold_keeps_visible_page_branches_and_lets_others_proceed(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "pg", [("frontend/src/app/page.tsx", "export default function Page() { return null }\n")])
    _branch(root, repo, "sc", [("scripts/build.py", "print('x')\n")])
    page_hold = [{"repo": str(repo), "owner": "owner-1", "until": "2027-02-01T00:00:00Z",
                  "why": "made-up page reason"}]
    out = M.run_tick(root=root, cfg={"auto": [], "pr_only": [str(repo)], "tests": {repo.name: "true"}, "page_hold": page_hold},
                     now=time.time())
    assert "held branch lane/pg-swarm by owner-1" in out and "page files frontend/src/app/page.tsx" in out, out
    assert train_state(root, "lane/pg-swarm").get("state") != "tested"
    assert train_state(root, "lane/sc-swarm").get("state") == "tested", out


def test_page_hold_ignores_branches_with_no_page_files_and_expired_entries(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "sc", [("scripts/build.py", "print('x')\n")])
    _branch(root, repo, "pg", [("site/index.html", "<html>new</html>\n")])
    hold = [{"repo": str(repo), "owner": "owner-1", "until": "2027-02-01T00:00:00Z", "why": "pages"}]
    cfg = {"auto": [], "pr_only": [str(repo)], "tests": {repo.name: "true"}, "page_hold": hold}
    out = M.run_tick(root=root, cfg=cfg, now=time.time())
    assert "held branch lane/pg-swarm by owner-1" in out and "held branch lane/sc-swarm" not in out, out
    assert train_state(root, "lane/sc-swarm").get("state") == "tested", out
    out2 = M.run_tick(root=root, cfg=cfg, now=time.time() + 40 * 86400)
    assert "held branch lane/pg-swarm" not in out2, out2
    assert train_state(root, "lane/pg-swarm").get("state") == "tested", out2
