"""boxes/mirror: a host path counts as mirrored only while the box says so and holds what the brief reads."""
import hashlib, importlib.util, json, pathlib, shutil, subprocess, types

import pytest

from conftest import mkrepo

from swarm.boxes import mirror


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()


def box(manifest):
    out = types.SimpleNamespace(returncode=0 if manifest else 1, stdout=json.dumps(manifest or {}).encode())
    return types.SimpleNamespace(available=lambda: True, host=lambda: "box", _ssh=lambda *a, **k: out)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(mirror, "_seen", {"at": 0.0, "host": None, "m": {}})


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"; repo = mkrepo(home / "sib"); (home / "c.json").write_text("{}")
    head = git(repo, "rev-parse", "HEAD")
    m = {"repos": {"sib": {"head": head, "refs": {"main": head}}}, "files": {"c.json": hashlib.sha256(b"{}").hexdigest()}}
    return home, repo, m


def test_nothing_is_mirrored_without_the_manifest(world):
    home, repo, _ = world
    assert not mirror.holds(box(None), repo / "a.txt", "", "", home)
    assert mirror.prelude(box(None), home / "own", home) == ""


def test_a_mirrored_path_holds_only_while_it_reads_the_same(world):
    home, repo, m = world
    held = lambda p, text="": mirror.holds(box(m), p, "", text, home)
    assert held(repo) and held(repo / "a.txt") and held(home / "c.json")
    assert not held(home / "other")
    (repo / "new.md").write_text("x"); assert not held(repo), "untracked beside it"
    assert held(repo / "a.txt")
    (repo / "a.txt").write_text("edited"); (home / "c.json").write_text("{ }")
    assert not held(repo / "a.txt") and not held(home / "c.json")


def test_a_branch_the_box_lacks_is_not_covered(world):
    home, repo, m = world
    git(repo, "branch", "lane/new")
    assert mirror.holds(box(m), repo, "", "read it", home)
    assert not mirror.holds(box(m), repo, "", "diff main..lane/new", home)


def test_the_prelude_links_the_host_path_of_the_tree(world, tmp_path):
    home, _, m = world
    job_home = tmp_path / "jobhome"; tree = tmp_path / "tree"; tree.mkdir(); (tree / "f").write_text("ok")
    pre = mirror.prelude(box(m), home / "own", home)
    r = subprocess.run(["bash", "-c", pre + f"cat {home}/own/f ~/own/f"], cwd=tree, env={"HOME": str(job_home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert r.stdout == "okok", r.stderr


def test_only_a_lane_that_reads_private_code_is_granted_the_mirror(monkeypatch):
    monkeypatch.setattr(mirror.pools, "LANES", {"any": (None, "g", False, 1), "pub": (None, "g", True, 1)})
    assert mirror.lane_may("any") and not mirror.lane_may("pub") and not mirror.lane_may("unknown")
    import sandbox_ssh
    asked = []
    monkeypatch.setattr(sandbox_ssh, "host", lambda: "box")
    monkeypatch.setattr(sandbox_ssh, "_jobctl", lambda *a, **k: asked.append(a) or "job1")
    sandbox_ssh.create("t"); sandbox_ssh.create("t", mirror=mirror.lane_may("pub")); sandbox_ssh.create("t", mirror=mirror.lane_may("any"))
    assert [a[4:] for a in asked] == [(), (), ("mirror",)]


def test_a_public_lane_never_leaves_the_host_for_a_mirrored_path(monkeypatch):
    from swarm.boxes import offload
    monkeypatch.setattr(offload.pools, "R", {"lanes": {"pub": {"boxes_only": True}, "any": {"boxes_only": True}}, "tick": {}})
    monkeypatch.setattr(mirror.pools, "LANES", {"any": (None, "g", False, 1), "pub": (None, "g", True, 1)})
    monkeypatch.setattr(offload, "box_available", lambda: True)
    monkeypatch.setattr(offload, "host_file_brief", lambda *a: False)
    monkeypatch.setattr(offload, "same_path_brief", lambda *a: True)
    assert offload.offload_why("pub", {"id": "x"}) == "" and offload.offload_why("any", {"id": "x"})


@pytest.fixture
def sync():
    script = pathlib.Path(__file__).parent.parent / "box" / "mirror_sync.py"
    if not script.exists(): pytest.skip("this copy has no box/ folder")
    spec = importlib.util.spec_from_file_location("mirror_sync", script)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def test_what_was_scanned_is_what_gets_sent(sync, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(sync, "leaks", lambda *a: "")
    before = git(repo, "rev-parse", "HEAD")
    why, info = sync.pin("repo", "sib", tmp_path / "pin")
    git(repo, "commit", "-q", "--allow-empty", "-m", "landed after the scan")
    assert why == "" and info["head"] == before and git(tmp_path / "pin", "rev-parse", "refs/heads/main") == before


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="no gitleaks")
def test_a_secret_typed_into_a_merge_is_found(sync, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    git(repo, "checkout", "-qb", "side"); (repo / "s").write_text("s"); git(repo, "add", "s"); git(repo, "commit", "-qm", "s")
    git(repo, "checkout", "-q", "main"); git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    fake = "ghp_" + "Zq7Lm2Xv9Rt4Kp8Wn3Bc6Yd1Hs5Fg0JaQe2U"[:36]
    (repo / "c.py").write_text(f"token = '{fake}'\n"); git(repo, "add", "c.py"); git(repo, "commit", "-qm", "merge")
    git(repo, "rm", "-q", "c.py"); git(repo, "commit", "-qm", "gone")
    assert sync.pin("repo", "sib", tmp_path / "pin")[0]


def test_everything_not_listed_and_passing_is_removed_from_the_box(sync, tmp_path):
    root = tmp_path / "root"
    for f in ("workspace/kept/a", "workspace/dropped/a", ".config/crss/kept.json", ".config/crss/old.json"):
        (root / f).parent.mkdir(parents=True, exist_ok=True); (root / f).write_text("x")
    (root / "linked").symlink_to(tmp_path)
    subprocess.run(["python3", "-c", sync.prune_script(str(root), ["workspace/kept", ".config/crss/kept.json", "linked"])], check=True)
    assert sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() or p.is_symlink()) == [".config/crss/kept.json", "workspace/kept/a"]
    assert tmp_path.is_dir() and not (root / "workspace" / "dropped").exists()
