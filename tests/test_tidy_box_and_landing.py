"""tidy's second-machine step and the scratch a landed job declared."""
import os
import pathlib
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.core import idle  # noqa: E402
from test_core_clean import CONF, env, git  # noqa: E402,F401
from swarm.core import clean  # noqa: E402


def test_box_step_pipes_the_script_over_the_configured_ssh(tmp_path, monkeypatch):
    assert idle.box("") == ""
    fake = tmp_path / "ssh"; fake.write_text('#!/bin/sh\necho "$@" > "$0.args"\nwc -l\necho "box: 1 GB freed"\n'); fake.chmod(0o755)
    conf = tmp_path / "box.env"; conf.write_text(f"BOX=h; ADMIN=a; SSH=({fake})\n")
    assert idle.box(str(conf)) == "box: 1 GB freed"
    assert (tmp_path / "ssh.args").read_text().split() == ["a@h", "bash", "-s"]
    fake.write_text("#!/bin/sh\nexit 255\n")
    assert idle.box(str(conf)).startswith("box: failed (exit 255")


def test_reap_removes_the_declared_scratch_of_the_landed_job(env):
    root, repo, e = env
    made, other = root / "work" / "made-scratch", root / "work" / "other-scratch"
    for d in (made, other):
        d.mkdir(parents=True); (d / "f").write_text("x")
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "j1.md").write_text(f"cwd: {repo}\nscratch: {made}\n")
    (root / "done" / "j2.md").write_text(f"cwd: {repo}\nscratch: {other}\n")
    git(repo, "branch", "lane/j1-swarm")
    removed = clean.tidy_reap(str(repo), ["lane/j1-swarm"], root=root, env=e)
    assert not made.exists() and other.exists()
    assert [pathlib.Path(p).name for p, _ in removed] == ["made-scratch"]


def test_reap_keeps_scratch_of_a_running_or_shared_job(env):
    root, repo, e = env
    mine, shared = root / "work" / "mine", root / "work" / "shared"
    for d in (mine, shared): d.mkdir(parents=True)
    for d in ("done", "taken", "queue"): (root / d).mkdir(exist_ok=True)
    (root / "taken" / "run.md").write_text(f"cwd: {repo}\nscratch: {mine}\n")
    (root / "done" / "j3.md").write_text(f"cwd: {repo}\nscratch: {shared}\n")
    (root / "queue" / "next.md").write_text(f"cwd: {repo}\nconsumes: {shared}\n")
    for b in ("lane/run-swarm", "lane/j3-swarm"): git(repo, "branch", b)
    assert clean.tidy_reap(str(repo), ["lane/run-swarm", "lane/j3-swarm"], root=root, env=e) == []
    assert mine.exists() and shared.exists()


def test_idle_keeps_a_repo_with_ignored_or_tag_only_work(tmp_path):
    def run(cwd, *a): subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(cwd), *a], check=True, capture_output=True)
    origin = tmp_path / "origin"; origin.mkdir(); run(origin, "init", "-q")
    (origin / ".gitignore").write_text("secret.env\nnode_modules/\n"); run(origin, "add", "."); run(origin, "commit", "-qm", "a")
    clone = tmp_path / "clone"; run(tmp_path, "clone", "-q", str(origin), str(clone))
    now = time.time() + 30 * 86400
    (clone / "node_modules").mkdir(); (clone / "node_modules" / "x").write_text("x")
    assert idle.inspect(str(clone), now - 86400, now)[0] is None
    (clone / "secret.env").write_text("only copy")
    assert idle.inspect(str(clone), now - 86400, now)[0] == "idle unlanded repo"
    (clone / "secret.env").unlink()
    run(clone, "commit", "-qm", "d", "--allow-empty"); run(clone, "tag", "keepme"); run(clone, "reset", "-q", "--hard", "HEAD~1")
    assert idle.inspect(str(clone), now - 86400, now)[0] == "idle unlanded repo"
