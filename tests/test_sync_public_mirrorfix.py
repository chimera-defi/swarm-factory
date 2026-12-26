"""fx-972-mirrorfix: guard accepts an older main .gitignore, test failures name the FAILED tests and keep tests.log, and export/guard/tests errors retry only when main moved."""
import json
import pathlib
import subprocess
import sys
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import sync_public  # noqa: E402


def git(repo, *a, check=True):
    r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    if check and r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout.strip()


def mkrepo(path):
    p = pathlib.Path(path)
    p.mkdir(parents=True)
    git(p, "init", "-q")
    git(p, "config", "user.name", "t")
    git(p, "config", "user.email", "t@t")
    return p


def commit_all(repo, msg):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg)
    return git(repo, "rev-parse", "HEAD")


def test_guard_accepts_an_older_main_gitignore_stripped(tmp_path):
    main = mkrepo(tmp_path / "main")
    (main / "keep.txt").write_text("k1\n")
    (main / ".gitignore").write_text("alpha\n!/INTERNALS.md\n")
    old = commit_all(main, "old")
    (main / ".gitignore").write_text("beta\n!/INTERNALS.md\n")
    main_sha = commit_all(main, "new")
    assert old != main_sha

    pub = mkrepo(tmp_path / "pub")
    (pub / "keep.txt").write_text("k1\n")
    (pub / ".gitignore").write_text("alpha\n")          # the stripped older version
    commit_all(pub, "public head")
    head = git(pub, "rev-parse", "HEAD")
    sync_public._guard(main, pub, main_sha, {"public_sha": "0" * 40})
    assert head


def test_guard_still_stops_unknown_gitignore(tmp_path):
    main = mkrepo(tmp_path / "main")
    (main / "keep.txt").write_text("k1\n")
    (main / ".gitignore").write_text("beta\n!/INTERNALS.md\n")
    main_sha = commit_all(main, "new")

    pub = mkrepo(tmp_path / "pub")
    (pub / "keep.txt").write_text("k1\n")
    (pub / ".gitignore").write_text("never-in-main\n")
    commit_all(pub, "public head")
    with pytest.raises(sync_public.MirrorError) as ei:
        sync_public._guard(main, pub, main_sha, {"public_sha": "0" * 40})
    assert ".gitignore" in str(ei.value)


def test_tests_failure_names_the_failed_tests_and_keeps_tests_log(tmp_path, monkeypatch):
    clone = tmp_path / "clone"
    clone.mkdir()
    state = tmp_path / "state"
    (state / "mirror").mkdir(parents=True)
    cmd = ("python3 -c \"import sys;print('FAILED tests/test_a.py::test_x - AssertionError: boom');"
           "print('FAILED tests/test_b.py::test_y');print('ERROR tests/test_c.py');"
           "sys.stderr.write('Installed 8 packages in 17ms\\n');sys.exit(1)\"")
    monkeypatch.setenv("SWARM_MIRROR_TEST", cmd)
    with pytest.raises(sync_public.MirrorError) as ei:
        sync_public._tests(state, clone)
    msg = str(ei.value)
    assert "test_a.py::test_x" in msg and "test_b.py::test_y" in msg
    assert "Installed 8 packages" not in msg
    log = state / "mirror" / "tests.log"
    assert log.is_file()
    text = log.read_text()
    assert "test_a.py::test_x" in text and "Installed 8 packages" in text and "boom" in text


def test_tests_failure_falls_back_to_the_tail_without_summary(tmp_path, monkeypatch):
    clone = tmp_path / "clone"
    clone.mkdir()
    state = tmp_path / "state"
    (state / "mirror").mkdir(parents=True)
    monkeypatch.setenv("SWARM_MIRROR_TEST", "python3 -c \"import sys;sys.stderr.write('Installed 8 packages in 17ms\\n');sys.exit(1)\"")
    with pytest.raises(sync_public.MirrorError) as ei:
        sync_public._tests(state, clone)
    assert "Installed 8 packages" in str(ei.value)
    assert (state / "mirror" / "tests.log").is_file()


def _fake_run(record, sha="deadbee"):
    def run(args, *a, **k):
        record.append(args if isinstance(args, str) else " ".join(str(x) for x in args))
        joined = args if isinstance(args, str) else " ".join(str(x) for x in args)
        if "export.sh" in joined:
            return types.SimpleNamespace(returncode=1, stdout="", stderr="export blew up")
        if "rev-parse" in joined and "main" in joined.split():
            return types.SimpleNamespace(returncode=0, stdout=sha + "\n", stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    return run


def test_a_tests_error_skips_the_tick_until_main_moves(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    sha = "deadbee"
    (state / "mirror.json").write_text(json.dumps({"main_sha": sha, "error": "tests: FAILED tests/test_a.py::test_x"}))
    record = []
    monkeypatch.setattr(sync_public.subprocess, "run", _fake_run(record, sha))
    assert sync_public._run(state) == 0
    assert not any("export.sh" in x for x in record)
    assert json.loads((state / "mirror.json").read_text())["error"].startswith("tests:")


def test_a_push_error_still_retries_each_tick(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    sha = "deadbee"
    (state / "mirror.json").write_text(json.dumps({"main_sha": sha, "error": "push: rejected"}))
    record = []
    monkeypatch.setattr(sync_public.subprocess, "run", _fake_run(record, sha))
    assert sync_public._run(state) == 1
    assert any("export.sh" in x for x in record)
