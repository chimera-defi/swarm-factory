"""A worktree or scratch copy of the code never acts for real (23 Dec: a copy ran a full maintenance pass on the live host)."""
import json, os, pathlib, shutil, subprocess, sys

import pytest

TOP = pathlib.Path(__file__).resolve().parents[1]
ACTING = ["ops_loop.py", "merge_train.py", "run.py", "swarm groom", "fill.py", "swarm flyrouter-guard", "swarm a37-watch", "swarm fw-meter", "swarm drops --requeue",
          "swarm train", "swarm tune", "swarm hamster-feed", "swarm restart", "swarm tick", "swarm caps deepseek=1", "swarm tidy", "swarm nudge", "swarm add x.md"]


def start(code, line, tmp, **env):
    script, *args = line.split()
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp), "SWARM_UV_RUN": "1", "SWARM_ROUTING": os.environ.get("SWARM_ROUTING") or os.path.expanduser("~/.config/crss/routing.json"), **env}
    return subprocess.run([sys.executable, str(code / script), *args], env=env, cwd=tmp, capture_output=True, text=True, timeout=60)


def copy_code(to):
    to.mkdir(parents=True)
    for f in [*TOP.glob("*.py"), *TOP.glob("*.json"), *TOP.glob("*.tsv"), TOP / "swarm"]:
        if f.name != "STATUS.tsv": shutil.copy2(f, to / f.name)
    shutil.copytree(TOP / "src", to / "src")
    return to


def swarm_calls(code, lines, tmp, **extra):
    driver = tmp / "drive_swarm.py"
    driver.write_text("""import contextlib, importlib.machinery, importlib.util, io, json, pathlib, sys
code = pathlib.Path(sys.argv[1]); lines = json.loads(sys.argv[2]); sys.path.insert(0, str(code))
ld = importlib.machinery.SourceFileLoader('swarm_copy', str(code / 'swarm'))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader('swarm_copy', ld)); ld.exec_module(m)
out = []
for line in lines:
    sys.argv = [str(code / 'swarm'), *line.split()]
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try: m.main(); rc = 0
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
            if not isinstance(e.code, int) and e.code: print(e.code, file=sys.stderr)
        except BaseException as e: rc, _ = 97, print(type(e).__name__ + ': ' + str(e), file=sys.stderr)
    out.append({'rc': rc, 'out': stdout.getvalue(), 'err': stderr.getvalue()})
print(json.dumps(out))
""")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp), "SWARM_UV_RUN": "1", "SWARM_ROUTING": os.environ.get("SWARM_ROUTING") or os.path.expanduser("~/.config/crss/routing.json"), **extra}
    r = subprocess.run([sys.executable, str(driver), str(code), json.dumps(lines)], env=env, cwd=tmp, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return json.loads(r.stdout)


@pytest.mark.parametrize("line", ACTING)
def test_a_copy_refuses_to_act(line, tmp_path):
    code = copy_code(tmp_path / "copy")
    r = start(code, line, tmp_path)
    assert r.returncode == 1 and "is a copy, not the installed swarm" in r.stderr, r.stdout + r.stderr
    assert not [p for p in code.iterdir() if p.is_dir() and p.name not in ("__pycache__", "src")], "the copy left state behind"


def test_a_copy_may_only_read_an_installed_swarm(tmp_path):
    code = copy_code(tmp_path / "copy"); root = tmp_path / "state"
    rel = root / "releases" / "abc"; rel.mkdir(parents=True); (rel / "STATE_ROOT").write_text(str(root)); (root / "current").symlink_to("releases/abc"); (root / "queue").mkdir()
    brief = root / "queue" / "x.md"; brief.write_text("cwd: /tmp\nlane: any\ndo it\n")
    acting = ("drop x --why void", "bump x 3", "land", "digest", "drain", "status", "pulse", "quota-pulse", "wait x --on-done")
    for line, r in zip(acting, swarm_calls(code, list(acting), tmp_path, SWARM_ROOT=str(root))):
        assert r["rc"] == 1 and "is a copy" in r["err"], line + r["out"] + r["err"]
    reading = ("show x", "stats", "fails", "study", "news", "peek x", "queue", "ls", "wait y", "ab any model", "sql select+1", f"lint-brief {brief}")
    for line, r in zip(reading, swarm_calls(code, list(reading), tmp_path, SWARM_ROOT=str(root))):
        assert r["rc"] != 97 and "is a copy" not in r["err"], line + r["err"]
    r = subprocess.run([sys.executable, "-c", "import sys, swarm_paths; from swarm.core import telemetry as T; T.connect().close(); T.query(sys.argv[1])", f"ATTACH DATABASE '{tmp_path}/new.db' AS x"], cwd=code, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}, capture_output=True, text=True)
    assert "too many attached" in r.stderr and not (tmp_path / "new.db").exists(), r.stderr
    assert brief.read_text().endswith("do it\n") and sorted(p.name for p in root.iterdir()) == ["current", "queue", "releases"]


def test_a_worktree_does_not_install_itself(tmp_path):
    code = copy_code(tmp_path / "copy"); (code / ".git").write_text("gitdir: elsewhere\n")
    r = start(code, "swarm deploy", tmp_path)
    assert r.returncode == 1 and "is a copy" in r.stderr and not (code / "releases").exists(), r.stdout + r.stderr


def test_the_guard_covers_the_ledger_and_the_bus(monkeypatch, tmp_path):
    import testguard
    monkeypatch.setattr(testguard, "LIVE", "/srv/ledger/swarm"); monkeypatch.setattr(testguard, "HITS", [])
    for event, args in (("open", ("/srv/ledger/ASKS.md", "a", os.O_WRONLY)), ("sqlite3.connect", ("/srv/ledger/swarm/telemetry.db",)), ("sqlite3.connect", ("file:/srv/ledger/swarm/telemetry.db?mode=rw",))):
        with pytest.raises(PermissionError): testguard.hook(event, args)
    testguard.hook("sqlite3.connect", ("file:/srv/ledger/swarm/telemetry.db?mode=ro",)); testguard.hook("sqlite3.connect", (":memory:",))
    assert len(testguard.HITS) == 3
    (tmp_path / testguard.BUS_CLI).write_text("")
    fd = os.open(tmp_path, os.O_RDONLY); testguard.hook("os.remove", ("x", fd)); monkeypatch.setattr(testguard, "TMP", ()); monkeypatch.setattr(testguard, "LIVE", str(tmp_path / "swarm"))
    with pytest.raises(PermissionError): testguard.hook("os.remove", ("x", fd))
    os.close(fd)
    with pytest.raises(FileNotFoundError): testguard.hook("subprocess.Popen", ("python3", ["python3", testguard.BUS_CLI, "post"], str(tmp_path), None))


def test_installed_knows_the_release_the_checkout_and_a_stranger(tmp_path):
    root = tmp_path / "state"
    rel = copy_code(root / "releases" / "abc"); (rel / "STATE_ROOT").write_text(str(root))
    copy_code(tmp_path / "other")
    for f in rel.glob("*.py"): shutil.copy2(f, root / f.name)
    (root / "current").symlink_to("releases/abc")
    ask = lambda code, **env: subprocess.run([sys.executable, "-c", "import swarm_paths; print(swarm_paths.installed())"], cwd=code, env={"PATH": "/usr/bin:/bin", **env}, capture_output=True, text=True).stdout.strip()
    assert ask(rel) == "True" and ask(root) == "True"
    assert ask(tmp_path / "other") == "False"
    assert ask(tmp_path / "other", SWARM_ROOT=str(root)) == "False"   # naming the live state does not make a copy the live code
