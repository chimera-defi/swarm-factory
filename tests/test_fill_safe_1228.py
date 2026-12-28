"""Repos listed only in repos.safe are owned sweep candidates like public ones."""
import os, subprocess, sys
from conftest import lane
from swarm.core import queue

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_fill_sweeps_repos_listed_in_safe(tmp_path, swarm_stack):
    st = swarm_stack({"any": lane()}, repos={"workspace": str(tmp_path) + "/", "public": [], "safe": ["repo"], "private": [], "extra_private": []})
    repo = tmp_path / "repo"
    repo.mkdir()
    for a in (("init", "-q", "-b", "main"), ("config", "user.email", "t@t"), ("config", "user.name", "t")):
        subprocess.run(["git", "-C", str(repo), *a], check=True)
    (repo / "f.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    assert queue.sweep_repos({"repos": {"safe": ["repo"]}}) == ["repo"]
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    p = subprocess.run([sys.executable, os.path.join(REPO, "src/swarm/fill.py"), "r1", "sec"], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    q = list((st.root / "queue").glob("sec-repo-*.md"))
    assert q, (p.stdout, p.stderr)
