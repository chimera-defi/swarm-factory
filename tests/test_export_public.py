"""The public export refuses a private desk name in the output instead of copying it."""
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent


def _repo(tmp_path, files, symlinks=()):
    src = tmp_path / "repo"
    src.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(src), *a], check=True, capture_output=True)
    git("init", "-b", "main")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    for rel, content in files.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    for rel, target in symlinks:
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, p)
    git("add", "-A")
    git("commit", "-m", "base")
    return src


def _export(tmp_path, src, report, rc=0):
    binp = tmp_path / "bin"
    binp.mkdir()
    gl = binp / "gitleaks"
    gl.write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do\n'
                  '  if [ "$1" = "--report-path" ]; then report="$2"; shift 2; else shift; fi\n'
                  'done\nprintf "%s" "$FAKE_GITLEAKS_REPORT" > "$report"\nexit "${FAKE_GITLEAKS_RC:-0}"\n')
    gl.chmod(0o755)
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"site": {"desks": {"swarm": "secret-desk-xyz"}}}))
    out = tmp_path / "out"
    env = {**os.environ, "PATH": f"{binp}:{os.environ.get('PATH', '')}", "FAKE_GITLEAKS_REPORT": report,
           "FAKE_GITLEAKS_RC": str(rc), "SWARM_ROUTING": str(routing), "SWARM_EXPORT_REPO": str(src)}
    r = subprocess.run(["bash", str(REPO / "export.sh"), str(out)], capture_output=True, text=True, env=env)
    return r, out


def test_export_refuses_malformed_gitleaks_report(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n"})
    r, _ = _export(tmp_path, src, "{not json", rc=0)
    assert r.returncode != 0 and "malformed" in r.stderr


def test_export_refuses_empty_report_with_leak_exit(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n"})
    r, _ = _export(tmp_path, src, "[]", rc=1)
    assert r.returncode != 0 and "empty" in r.stderr


def test_export_refuses_private_name_in_path_and_symlink_target(tmp_path):
    src = _repo(tmp_path, {"src/secret-desk-xyz.txt": "public\n"}, [("src/link.txt", "/opt/private/secret-desk-xyz/file")])
    r, _ = _export(tmp_path, src, "[]", rc=0)
    assert r.returncode != 0 and "private name" in r.stderr
    assert "src/secret-desk-xyz.txt" in r.stderr and "src/link.txt" in r.stderr


def test_export_refuses_home_path_email_and_dead_link(tmp_path):
    src = _repo(tmp_path, {"README.md": "[gone](docs/missing.md) [ok](src/a.py) [web](https://example.com/x)\n",
                           "src/a.py": "p = '/ho" "me/someone/x'\nm = 'someone" "@mail.test', 'a.b@example.com'\n"})
    r, _ = _export(tmp_path, src, "[]", rc=0)
    assert r.returncode != 0
    assert sorted(r.stderr.splitlines()) == ["export: dead link in README.md:1: docs/missing.md",
                                             "export: email in src/a.py:2: someone" "@mail.test",
                                             "export: home path in src/a.py:1: /ho" "me/someone"]


def test_export_keeps_tests_exemption_for_gitleaks_findings(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n", "tests/test_x.py": "print('ok')\n"})
    report = json.dumps([{"File": "tests/test_x.py", "StartLine": 1, "RuleID": "generic-api-key"}])
    r, _ = _export(tmp_path, src, report, rc=1)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks is required by export.sh")
def test_export_refuses_private_desk_name(tmp_path):
    src = tmp_path / "repo"
    src.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(src), *a], check=True, capture_output=True)
    git("init", "-b", "main")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (src / "README.md").write_text("public readme\n")
    (src / "src").mkdir()
    (src / "src" / "leak.py").write_text("owner = 'secret-desk-xyz'\n")
    git("add", "README.md", "src/leak.py")
    git("commit", "-m", "base")
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"site": {"desks": {"swarm": "secret-desk-xyz"}}}))
    out = tmp_path / "out"
    env = {**os.environ, "SWARM_ROUTING": str(routing), "SWARM_EXPORT_REPO": str(src)}
    r = subprocess.run(["bash", str(REPO / "export.sh"), str(out)], capture_output=True, text=True, env=env)
    assert r.returncode != 0
    assert "private name" in r.stderr and "secret-desk-xyz" in r.stderr
    assert (out / "src" / "leak.py").exists()
    assert not (out / ".git").exists()


def test_export_refuses_launcher_ledger_home_path(tmp_path):
    src = _repo(tmp_path, {"src/a.py": "ledger = HOME / '.sessions/" + "launcher-ledger'\n"})
    r, _ = _export(tmp_path, src, "[]", rc=0)
    assert r.returncode != 0 and "home path in src/a.py:1" in r.stderr


def test_export_refuses_bus_home_literal(tmp_path):
    src = _repo(tmp_path, {"src/a.py": "cwd = HOME / '" + "agent-host-chat-control'\n"})
    r, _ = _export(tmp_path, src, "[]", rc=0)
    assert r.returncode != 0 and "home path in src/a.py:1" in r.stderr


def test_ops_loop_ledger_is_configurable(tmp_path):
    assert ".sessions/" + "launcher-ledger" not in (REPO / "ops_loop.py").read_text()
    assert "agent-host-chat-control" not in (REPO / "ops_loop.py").read_text()
    routing = tmp_path / "routing.json"
    cfg = json.loads((REPO / "examples" / "routing.example.json").read_text())
    cfg["site"]["ledger"] = str(tmp_path / "from-config")
    routing.write_text(json.dumps(cfg))
    env = {**os.environ, "SWARM_LEDGER": str(tmp_path / "from-env"), "SWARM_ROUTING": str(routing),
           "SWARM_ROOT": str(tmp_path / "state"), "SWARM_TEST": "1"}
    out = subprocess.check_output([sys.executable, "-c", "import ops_loop; print(ops_loop.LEDGER)"],
                                  cwd=REPO, env=env, text=True).strip()
    assert out == str(tmp_path / "from-env")
    del env["SWARM_LEDGER"]
    out = subprocess.check_output([sys.executable, "-c", "import ops_loop; print(ops_loop.LEDGER)"],
                                  cwd=REPO, env=env, text=True).strip()
    assert out == str(tmp_path / "from-config")

def test_export_drops_tests_that_need_private_docs_or_reports(tmp_path):
    src = _repo(tmp_path, {
        "README.md": "public\n",
        "tests/test_land_rate_kind.py": "x = 1\n",
        "tests/test_typerank_784.py": "x = 1\n",
        "tests/test_no_conflict_markers.py": "x = 1\n",
        "tests/test_keep.py": "x = 1\n",
    })
    r, out = _export(tmp_path, src, "[]", rc=0)
    assert r.returncode == 0, r.stderr
    for name in ("test_land_rate_kind.py", "test_typerank_784.py", "test_no_conflict_markers.py"):
        assert not (out / "tests" / name).exists(), name
    assert (out / "tests" / "test_keep.py").exists()
