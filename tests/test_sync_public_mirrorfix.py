"""fx-972-mirrorfix: guard accepts an older main .gitignore, test failures name the FAILED tests and keep tests.log, and export/guard/tests errors retry only when main moved."""
import json
import pathlib
import subprocess
import sys
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from swarm.addons import sync_public  # noqa: E402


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


def test_the_copy_test_run_cannot_reach_this_installation(tmp_path, monkeypatch):
    """A test in the public copy that syncs would otherwise push to the real mirror, or write the real state."""
    for key in ("SWARM_MIRROR_REMOTE", "SWARM_MIRROR_REPO", "SWARM_ROOT"):
        monkeypatch.setenv(key, str(tmp_path / "real"))
    monkeypatch.setenv("SWARM_MIRROR_TEST", "env | grep -E '^SWARM_(MIRROR_|ROOT=)' && exit 1; exit 0")
    sync_public._tests(tmp_path, tmp_path)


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


def test_a_tests_error_skips_the_tick_until_main_moves(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    state.mkdir()
    sha = "deadbee"
    monkeypatch.setenv("SWARM_MIRROR_REMOTE", str(tmp_path / "public.git"))
    (state / "mirror.json").write_text(json.dumps({"main_sha": sha, "config": sync_public._config_hash(), "error": "tests: FAILED tests/test_a.py::test_x"}))
    record = []
    monkeypatch.setattr(sync_public.subprocess, "run", _fake_run(record, sha))
    assert sync_public._run(state) == 1
    assert "not retried: tests: FAILED tests/test_a.py::test_x" in capsys.readouterr().err
    assert not any("export.sh" in x for x in record)
    assert json.loads((state / "mirror.json").read_text())["error"].startswith("tests:")


def test_a_push_error_still_retries_each_tick(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    sha = "deadbee"
    monkeypatch.setenv("SWARM_MIRROR_REMOTE", str(tmp_path / "public.git"))
    (state / "mirror.json").write_text(json.dumps({"main_sha": sha, "error": "push: rejected"}))
    record = []
    monkeypatch.setattr(sync_public.shutil, "which", lambda name: name)
    monkeypatch.setattr(sync_public.subprocess, "run", _fake_run(record, sha))
    assert sync_public._run(state) == 1
    assert any("export.sh" in x for x in record)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A repository with an export script, an empty public copy, and stand-ins for the token scanner and the bus."""
    main, public, state, bins = mkrepo(tmp_path / "main"), tmp_path / "public.git", tmp_path / "state", tmp_path / "bin"
    git(main, "checkout", "-q", "-b", "main", check=False)
    (main / "scripts").mkdir()
    (main / "scripts/export.sh").write_text('echo export >> "$ORDER"; [ -z "$EXPORT_FAILS" ] || { echo "export: email in a.txt:1" >&2; exit 1; }\n'
                                            'mkdir -p "$1" && git -C "$SWARM_EXPORT_REPO" archive "$SWARM_EXPORT_REF" | tar xf - -C "$1"\n')
    (main / "a.txt").write_text("first\n")
    commit_all(main, "one")
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(public)], check=True)
    state.mkdir(); bins.mkdir()
    (bins / "gitleaks").write_text('#!/bin/sh\necho scan >> "$ORDER"\n')
    (bins / "gitleaks").chmod(0o755)
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"site": {"launcher": "seat-launcher-77"}, "export": {
        "remote": str(public), "alert": "", "test_cmd": 'echo tests >> "$ORDER"; [ -z "$TESTS_FAIL" ]'}}))
    monkeypatch.setattr(sync_public.settings.config, "PATH", routing)
    for name, value in {"ORDER": tmp_path / "order", "SWARM_MIRROR_REPO": main, "SWARM_ROUTING": routing, "PATH": f"{bins}:/usr/bin:/bin"}.items():
        monkeypatch.setenv(name, str(value))
    published = lambda: subprocess.run(["git", "-C", str(public), "log", "--format=%s", "main"], capture_output=True, text=True).stdout.splitlines()
    result = lambda: json.loads((state / "mirror.json").read_text())
    order = lambda: (tmp_path / "order").read_text().split()
    return types.SimpleNamespace(main=main, public=public, state=state, bins=bins, routing=routing, published=published, result=result, order=order)


def test_a_sync_checks_then_tests_then_publishes_and_reports_what_is_new(world):
    assert sync_public._run(world.state) == 0, world.result()
    assert len(world.published()) == 1 and world.order() == ["export", "scan", "tests"]
    (world.main / "a.txt").write_text("first\nsecond\n")
    (world.main / "b.txt").write_text("++ odd\n")
    commit_all(world.main, "two")
    assert sync_public._run(world.state) == 0, world.result()
    report = (world.state / "mirror/changes.md").read_text()
    assert len(world.published()) == 2 and "- a.txt: 1 lines added" in report and "+second" in report and "+++ odd" in report and "+first" not in report


def test_a_new_remote_gets_the_copy_and_the_former_one_nothing_more(world, tmp_path):
    who = lambda bare: subprocess.run(["git", "-C", str(bare), "log", "--format=%an %ae %cn %ce", "main"], capture_output=True, text=True).stdout.splitlines()
    assert sync_public._run(world.state) == 0, world.result()
    assert who(world.public) == ["swarm-mirror swarm-mirror@localhost swarm-mirror swarm-mirror@localhost"]
    other, cfg = tmp_path / "other.git", json.loads(world.routing.read_text())
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(other)], check=True)
    cfg["export"] |= {"remote": str(other), "author": "Public Name <public@example.com>"}
    world.routing.write_text(json.dumps(cfg))
    assert sync_public._run(world.state) == 0, world.result()   # main has not moved, the destination has
    assert who(other) == ["Public Name public@example.com Public Name public@example.com"] and len(world.published()) == 1


@pytest.mark.parametrize("broken,error", [("EXPORT_FAILS", "export: "), ("TESTS_FAIL", "tests: ")])
def test_a_failed_export_or_suite_publishes_nothing(world, monkeypatch, broken, error):
    monkeypatch.setenv(broken, "1")
    assert sync_public._run(world.state) == 1
    assert world.result()["error"].startswith(error) and world.published() == []


def test_the_second_check_refuses_what_a_weakened_export_let_through(world):
    (world.main / "a.txt").write_text("ask seat-launcher-77\n")
    commit_all(world.main, "leak")
    assert sync_public._run(world.state) == 1
    error = world.result()["error"]
    assert error == "check: private value (site.launcher) in a.txt" and world.published() == [] and "tests" not in world.order()


def test_a_review_command_can_refuse_what_is_new(world):
    cfg = json.loads(world.routing.read_text())
    cfg["export"]["review_cmd"] = ["sh", "-c", 'grep -q "+first" "$0" && echo "not this" && exit 1', "{file}"]
    world.routing.write_text(json.dumps(cfg))
    assert sync_public._run(world.state) == 1
    assert world.result()["error"] == "review: not this" and world.published() == []


def test_nothing_is_published_without_the_scanner_or_while_held(world, monkeypatch):
    (world.state / "mirror").mkdir()
    (world.state / "mirror/HOLD").write_text("")
    assert sync_public._run(world.state) == 0 and world.published() == [] and not (world.state / "mirror.json").exists()
    (world.state / "mirror/HOLD").unlink()
    (world.bins / "gitleaks").unlink()
    monkeypatch.setattr(sync_public.shutil, "which", lambda name: None)
    assert sync_public._run(world.state) == 1
    assert "gitleaks not found" in world.result()["error"] and world.published() == []


def test_a_failed_run_prints_every_finding_line_but_no_value(world, capsys):
    """The reason used to sit in mirror.json only: the terminal showed nothing at all."""
    (world.main / "a.txt").write_text("ask seat-launcher-77\n")
    (world.main / "seat-launcher-77.txt").write_text("seat-launcher-77\n")
    commit_all(world.main, "leak")
    assert sync_public._run(world.state) == 1
    err = capsys.readouterr().err
    assert "check: private value (site.launcher) in a.txt\n" in err and "in ****************.txt" in err
    assert "seat-launcher-77" not in err + world.result()["error"]


def test_an_export_error_keeps_one_prefix(world):
    (world.main / "scripts/export.sh").write_text('echo "export: private value (export.private) in a.txt:1" >&2; exit 1\n')
    commit_all(world.main, "two")
    assert sync_public._run(world.state) == 1
    assert world.result()["error"] == "export: private value (export.private) in a.txt:1"


def test_every_export_finding_is_printed_not_only_the_last(world, capsys):
    (world.main / "scripts/export.sh").write_text('echo "export: email in a.txt:1" >&2; echo "export: home path in b.txt:2" >&2; exit 1\n')
    commit_all(world.main, "two findings")
    assert sync_public._run(world.state) == 1
    assert capsys.readouterr().err == "export: email in a.txt:1\nexport: home path in b.txt:2\n"


def test_a_fixed_export_setting_is_tried_again_without_a_new_commit(world, capsys):
    cfg = json.loads(world.routing.read_text())
    good, cfg["export"]["test_cmd"] = cfg["export"]["test_cmd"], "false"
    world.routing.write_text(json.dumps(cfg))
    assert sync_public._run(world.state) == 1
    capsys.readouterr()
    assert sync_public._run(world.state) == 1   # nothing changed: not run again, and not reported as fine
    assert capsys.readouterr().err.startswith("not retried: tests: ") and world.published() == []
    cfg["export"]["test_cmd"] = good
    world.routing.write_text(json.dumps(cfg))
    assert sync_public._run(world.state) == 0, world.result()
    assert len(world.published()) == 1


def test_without_a_remote_nothing_is_published_and_nothing_fails(world, capsys):
    cfg = json.loads(world.routing.read_text())
    remote, cfg["export"]["remote"] = cfg["export"]["remote"], ""
    world.routing.write_text(json.dumps(cfg))
    assert sync_public._run(world.state) == 0
    assert capsys.readouterr().out == "export.remote is not set; nothing published\n"
    assert not (world.state / "mirror.json").exists() and not (world.main.parent / "order").exists()
    (world.state / "mirror.json").write_text(json.dumps({"main_sha": "x", "error": "export: old"}))   # left by an earlier release
    assert sync_public._run(world.state) == 0 and not (world.state / "mirror.json").exists()
    cfg["export"]["remote"] = remote
    world.routing.write_text(json.dumps(cfg))
    assert sync_public._run(world.state) == 0 and len(world.published()) == 1


def test_a_failed_first_sync_leaves_nothing_in_the_public_history(world, monkeypatch):
    """With an empty public copy the refused snapshot stayed in the local clone and was pushed under the next good one."""
    (world.main / "a.txt").write_text("not ready\n")
    commit_all(world.main, "rough")
    monkeypatch.setenv("TESTS_FAIL", "1")
    assert sync_public._run(world.state) == 1
    monkeypatch.delenv("TESTS_FAIL")
    (world.main / "a.txt").write_text("ready\n")
    commit_all(world.main, "fixed")
    assert sync_public._run(world.state) == 0, world.result()
    assert len(world.published()) == 1 and "not ready" not in git(world.public, "log", "-p", "main")


def test_the_guard_prints_every_path_it_refuses(tmp_path, world, capsys):
    """The stored line names eight; the terminal gets them all."""
    assert sync_public._run(world.state) == 0, world.result()
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(world.public), str(other)], check=True)
    for i in range(11):
        (other / f"extra{i:02}.txt").write_text(f"only here {i}\n")
    commit_all(other, "extra")
    git(other, "push", "-q", "origin", "main")
    (world.main / "a.txt").write_text("next\n")
    commit_all(world.main, "next")
    capsys.readouterr()
    assert sync_public._run(world.state) == 1
    assert "extra10.txt" in capsys.readouterr().err and "extra10.txt" not in world.result()["error"]
