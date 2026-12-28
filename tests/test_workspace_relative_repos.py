import os
import subprocess
import sys

from conftest import REPO, lane, mkrepo


def test_fill_landing_joins_workspace_without_trailing_slash(swarm_stack, tmp_path):
    ws = tmp_path / "workspace"
    st = swarm_stack({"any": lane()}, repos={"workspace": str(ws), "public": ["repo"], "private": [], "extra_private": []}, landing={"auto": ["repo"]})
    fill = st.load("swarm.fill")
    assert os.path.realpath(ws / "repo") in fill.LANDING


def test_fill_main_queues_repo_under_workspace_without_trailing_slash(swarm_stack, tmp_path):
    ws = tmp_path / "workspace"
    repo = mkrepo(ws / "repo")
    st = swarm_stack({"any": lane()}, repos={"workspace": str(ws), "public": ["repo"], "private": [], "extra_private": []})
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    env.pop("SWARM_SWEEP_DUE", None)
    p = subprocess.run([sys.executable, str(REPO / "src/swarm/fill.py"), "r1", "hunt"], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    queued = list((st.root / "queue").glob("hunt-repo-*.md"))
    assert queued and f"cwd: {repo}\n" in queued[0].read_text(), p.stdout


def test_public_repo_under_workspace_without_trailing_slash(swarm_stack, tmp_path):
    ws = tmp_path / "workspace"
    repo = mkrepo(ws / "repo")
    stack = swarm_stack({"plain": lane()}, repos={"workspace": str(ws), "public": ["repo"]})
    run = stack.load("run")
    assert run.public(str(repo))


def test_tilde_repos_keep_home_and_join(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"
    repo = mkrepo(home / "repo")
    monkeypatch.setenv("HOME", str(home))
    ws = tmp_path / "workspace"
    st = swarm_stack({"plain": lane()}, repos={"workspace": str(ws), "public": ["~/repo"], "private": [], "extra_private": []}, landing={"auto": ["~/repo"]})
    fill = st.load("swarm.fill")
    assert os.path.realpath(repo) in fill.LANDING
    run = st.load("run")
    assert run.public(str(repo))
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    env.pop("SWARM_SWEEP_DUE", None)
    p = subprocess.run([sys.executable, str(REPO / "src/swarm/fill.py"), "r1", "hunt"], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    queued = list((st.root / "queue").glob("hunt-repo-*.md"))
    assert queued and f"cwd: {repo}\n" in queued[0].read_text(), p.stdout
