"""ASKS 1113: ops duty CPU cuts keep the same answers."""
import pathlib

from conftest import git, mkrepo


def test_supply_marked_many_matches_marked_and_uses_one_process(tmp_path, monkeypatch):
    from swarm.core import supply as Q
    repo = mkrepo(tmp_path / "repo")
    (repo / "marked.py").write_text("#!/usr/bin/env python\n# Copyright (c) 2026 vendor\nx = 1\n")
    (repo / "late.py").write_text("x = 1\n" * 8 + "copyright (c) vendor\n")
    (repo / "plain.py").write_text("def f(): return 1\n")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "files")
    paths = ["plain.py", "marked.py", "late.py", "gone.py"]

    def gq(r, *a):
        import subprocess
        x = subprocess.run(["git", "-C", str(r), *a], capture_output=True, text=True)
        return x.stdout if x.returncode == 0 else None
    env = type("E", (), {"gq": staticmethod(gq)})()
    want = [Q.marked(str(repo), "main", p, env=env) for p in paths]
    assert want == [False, True, False, False]
    calls = []
    real = Q.subprocess.Popen
    def popen(*a, **k):
        calls.append(a[0]); return real(*a, **k)
    monkeypatch.setattr(Q.subprocess, "Popen", popen)
    got = list(Q.marked_many(str(repo), "main", paths))
    assert got == list(zip(paths, want)) and len(calls) == 1
