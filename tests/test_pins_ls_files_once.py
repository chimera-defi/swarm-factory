"""A queue pass asks git ls-files once per question and again after the index changes."""
import subprocess, types

from swarm.boxes import pins


def test_ls_files_is_asked_once_per_index_state(tmp_path, monkeypatch):
    def git(cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()
    calls = []
    monkeypatch.setattr(pins, "_run", types.SimpleNamespace(git=lambda cwd, *a: calls.append(a) or git(cwd, *a)))
    monkeypatch.setattr(pins, "_ls", {})
    git(tmp_path, "init", "-q")
    (tmp_path / "notes.txt").write_text("x")
    assert [pins._ls_files(tmp_path, "--", "notes.txt") for _ in range(3)] == ["", "", ""]
    assert len(calls) == 1
    git(tmp_path, "add", "notes.txt")
    assert pins._ls_files(tmp_path, "--", "notes.txt") == "notes.txt"
    assert len(calls) == 2
