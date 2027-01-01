"""The host pin a no-git brief earns is its real reason, not the catch-all no-git-tree label."""
import subprocess

from conftest import lane

from swarm.boxes import offload as off


def _boxed_out(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("reached a box")

    monkeypatch.setattr(off, "sandbox_once", boom)
    return boom


def test_a_no_git_brief_pinned_by_its_files_keeps_their_reason_not_no_git_tree(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    import os
    monkeypatch.setenv("HOME", str(home))
    st = swarm_stack({"free": lane(model="f/m")})
    r = st.load("run")
    d = home / "norepo"; d.mkdir()
    secret = d / "notes.txt"; secret.write_text('api_key = "|abcdef123456"\n'.replace("|", ""))
    out = home / "out.tsv"
    brief = f"Read {secret}\nWrite {out}\n"
    task = {"id": "pin-lab-1", "cwd": str(d), "brief": brief, "opts": {"output": str(out)}}
    monkeypatch.setattr(r.sandbox_ssh, "host", lambda: "fake")
    monkeypatch.setattr(r.sandbox_ssh, "signed_in", lambda n: True)
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(r.sandbox_ssh, "denied", lambda p: False)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r, "offload_why", lambda *a: "load")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "load")
    _boxed_out(monkeypatch)
    got = r.offload("free", task, None, brief, 60)
    assert got is None
    assert task.get("host_reason") == "brief names host path", task.get("host_reason")


def test_a_no_git_brief_in_a_denied_folder_keeps_the_deny_reason(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    st = swarm_stack({"free": lane(model="f/m")})
    r = st.load("run")
    d = home / "deniedrepo"; d.mkdir()
    brief = "Scan this folder.\n"
    task = {"id": "pin-lab-2", "cwd": str(d), "brief": brief, "opts": {}}
    monkeypatch.setattr(r.sandbox_ssh, "host", lambda: "fake")
    monkeypatch.setattr(r.sandbox_ssh, "signed_in", lambda n: True)
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(r.sandbox_ssh, "denied", lambda p: True)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r, "offload_why", lambda *a: "load")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "load")
    _boxed_out(monkeypatch)
    got = r.offload("free", task, None, brief, 60)
    assert got is None
    assert task.get("host_reason") == "repo denied on box", task.get("host_reason")


def test_an_unborn_repo_keeps_the_no_git_tree_pin(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    st = swarm_stack({"free": lane(model="f/m")})
    r = st.load("run")
    g = home / "unborn"; g.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(g)], check=True)
    (g / "f.py").write_text("x")
    head = r.git(g, "rev-parse", "HEAD")
    tree = (str(g), str(g), "main", head or "")
    brief = "Fix f.\n"
    task = {"id": "pin-lab-3", "cwd": str(g), "brief": brief, "opts": {}}
    monkeypatch.setattr(r.sandbox_ssh, "host", lambda: "fake")
    monkeypatch.setattr(r.sandbox_ssh, "signed_in", lambda n: True)
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(r.sandbox_ssh, "denied", lambda p: False)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r, "offload_why", lambda *a: "load")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "load")
    _boxed_out(monkeypatch)
    got = r.offload("free", task, tree, brief, 60)
    assert got is None
    assert task.get("host_reason") == "other: no git tree", task.get("host_reason")
