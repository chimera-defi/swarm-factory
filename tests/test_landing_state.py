"""Landing state: proof on main, damaged-branch blocklist, full accounting,
non-destructive archival and sibling closure, each against a temporary git repo."""
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core.landing import state

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=ENV).stdout.strip()


def mkrepo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo


def commit_on(repo, branch, name=None):
    git(repo, "checkout", "-q", "-B", branch)
    (repo / (name or branch.replace("/", "-") + ".txt")).write_text(branch + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", branch)
    return git(repo, "rev-parse", "HEAD")


def ref(repo, name):
    done = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", name],
                          capture_output=True, text=True, env=ENV)
    return done.stdout.strip() if done.returncode == 0 else None


def test_undo_blocklist_refuses_damaged_branches(tmp_path):
    path = tmp_path / "UNDO_BRANCHES.txt"
    path.write_text(
        "# damaged branches, never land these\n"
        "lane/bad-one-swarm\n"
        "\n"
        "lane/bad-two-swarm\tundo put the tree back\n"
        "refs/heads/lane/bad-three-swarm\n"
        "- lane/bad-four-swarm\n"
    )
    blocked = state.load_undo_blocklist(path)
    assert blocked == {"lane/bad-one-swarm", "lane/bad-two-swarm",
                       "refs/heads/lane/bad-three-swarm", "lane/bad-four-swarm"}
    assert state.is_blocked_undo("lane/bad-one-swarm", blocked)
    assert state.is_blocked_undo("refs/heads/lane/bad-two-swarm", blocked)
    assert state.is_blocked_undo("lane/bad-three-swarm", blocked)
    assert not state.is_blocked_undo("lane/good-swarm", blocked)
    assert not state.is_blocked_undo("lane/bad-one-swarm", set())
    assert state.load_undo_blocklist(tmp_path / "missing.txt") == set()


def test_archive_branch_moves_ref_and_keeps_commit(tmp_path):
    repo = mkrepo(tmp_path)
    sha = commit_on(repo, "lane/foo-swarm")
    git(repo, "checkout", "-q", "main")
    assert state.archive_branch(repo, "lane/foo-swarm", reason="landed on main")
    assert ref(repo, "refs/archive/lane/foo-swarm") == sha
    assert ref(repo, "refs/heads/lane/foo-swarm") is None
    assert subprocess.run(["git", "-C", str(repo), "cat-file", "-e", sha]).returncode == 0
    assert not state.archive_branch(repo, "lane/foo-swarm", reason="landed on main")


def test_archive_branch_never_clobbers_a_different_archive(tmp_path):
    repo = mkrepo(tmp_path)
    first = commit_on(repo, "lane/x")
    git(repo, "checkout", "-q", "main")
    assert state.archive_branch(repo, "refs/heads/lane/x", reason="one")
    second = commit_on(repo, "lane/x", name="second.txt")
    assert second != first
    git(repo, "checkout", "-q", "main")
    assert not state.archive_branch(repo, "lane/x", reason="two")
    assert ref(repo, "refs/archive/lane/x") == first
    assert ref(repo, "refs/heads/lane/x") == second


def test_sibling_branches_finds_every_copy():
    branches = [
        "lane/foo-1223-swarm",
        "rv-foo-1223",
        "rv2-foo-1223",
        "rb-foo-1223",
        "rbb-foo-1223",
        "res-foo-1223",
        "resb-foo-1223",
        "lane/foo-1223-swarm-cont",
        "rv-foo-1223-again",
        "rv-foo-1223-rq",
        "rv-foo-1223-train",
        "lane/bar-1223-swarm",
        "rv-bar-1223",
    ]
    assert state.sibling_branches(branches, "foo-1223") == branches[:11]
    assert state.sibling_branches(branches, "rv-foo-1223") == [
        b for b in branches[:11] if b != "rv-foo-1223"]
    assert state.sibling_branches(branches, "bar-1223") == [
        "lane/bar-1223-swarm", "rv-bar-1223"]
    assert state.sibling_branches([], "foo") == []


def test_reused_id_drop_keeps_old_done(tmp_path):
    import json, shutil
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from swarm.core.landing import train as M

    T = tmp_path / "root"
    T.mkdir()
    for f in [ROOT / "swarm", *ROOT.glob("*.py")]:
        shutil.copy2(f, T / f.name)
    shutil.copytree(ROOT / "src", T / "src")
    for d in ("queue", "done"):
        (T / d).mkdir()
    (T / "STATUS.tsv").write_text("2026-12-21T19:50Z\t-\trb-x\tdropped\trb branch landed landed:8e0c596e7dcdb9b4be9f396a9a8e3c2dd3a13d7b\n")
    (T / "LAND_READY.tsv").write_text("")
    routing = {"lanes": {"free": {"tool": "opencode", "model": "m", "gateway": "g", "privacy": "any", "cap": 1,
                                  "time_limit_s": 60, "cost": 0}},
               "kinds": {}, "repos": {"workspace": str(T), "public": [], "safe": [], "private": [], "shared_dirs": []},
               "quota": {}, "schedule": {"total": 1}}
    (T / "routing.json").write_text(json.dumps(routing))
    env = {**{k: v for k, v in os.environ.items() if k not in ("CRSS_SESSION", "TMUX", "SWARM_BY")},
           "SWARM_UV_RUN": "1", "SWARM_ROUTING": str(T / "routing.json")}
    swarm = lambda *a: subprocess.run([sys.executable, str(T / "swarm"), *a], env=env, capture_output=True, text=True)
    old = T / "done" / "rb-x.md"
    old.write_text("old landed brief\n")
    queued = T / "queue" / "rb-x.md"
    text = f"cwd: {T}\nlane: any\nresolve again\n"
    queued.write_text(text)
    r = swarm("drop", "rb-x", "--why", "operator: duplicate of the landed resolver")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert old.read_text() == "old landed brief\n", "the old done file must be kept"
    assert not queued.exists(), "the queued copy must be gone"
    suffixed = sorted((T / "done").glob("rb-x.dropped-*.md"))
    assert len(suffixed) == 1 and suffixed[0].read_text() == text, suffixed
    rows = (T / "STATUS.tsv").read_text().splitlines()
    assert rows[-1].split("\t")[1:] == ["-", "rb-x", "dropped", "operator: duplicate of the landed resolver"], rows[-1]
    dropped = (T / "dropped.tsv").read_text()
    assert "lane/rb-x-swarm\toperator: duplicate of the landed resolver\t" in dropped, dropped
    assert "already exists" not in r.stdout + r.stderr

    root = tmp_path / "root3"
    root.mkdir()
    (root / "STATUS.tsv").write_text("2026-12-21T19:50Z\t-\trb-repoB-nr\tdropped\tlanded:8e0c596e7dcdb9b4be9f396a9a8e3c2dd3a13d7b\n")
    assert M._dropped_landed(root, "rb-repoB-nr") and M._dropped_landed(root, "rb-repoB-nr-abc123")
    assert not M._dropped_landed(root, "rb-repoB-other")


def test_git_str_is_the_shared_landing_git_read(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    assert state.git_str(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert state.git_str(repo, "rev-parse", "--verify", "-q", "missing") == ""
    assert state.git_str(repo, "rev-parse", "--verify", "-q", "missing", failure=None) is None
    assert state.git_str(repo, "rev-parse", "--verify", "-q", "missing", combine=True) == ""
    assert state.git_str(repo, "rev-parse", "--abbrev-ref", "HEAD", combine=True) == "main"
