"""The public copy is refused when anything private is in it, and the refusal never repeats the private thing.
Leaks are put together at run time: the check reads this file too."""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent


def _repo(tmp_path, files, symlinks=()):
    src = tmp_path / "repo"
    src.mkdir(parents=True)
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


def _export(tmp_path, src, report="[]", rc=0, conf=None, strict=False):
    binp = tmp_path / "bin"
    binp.mkdir()
    gl = binp / "gitleaks"
    gl.write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do\n'
                  '  if [ "$1" = "--report-path" ]; then report="$2"; shift 2; else shift; fi\n'
                  'done\nprintf "%s" "$FAKE_GITLEAKS_REPORT" > "$report"\nexit "${FAKE_GITLEAKS_RC:-0}"\n')
    gl.chmod(0o755)
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"site": {"desks": {"swarm": "secret-desk-xyz"}}} if conf is None else conf))
    out = tmp_path / "out"
    env = {**os.environ, **({"SWARM_EXPORT_STRICT": "1"} if strict else {}), "PATH": f"{binp}:{os.environ.get('PATH', '')}", "FAKE_GITLEAKS_REPORT": report,
           "FAKE_GITLEAKS_RC": str(rc), "SWARM_ROUTING": str(routing), "SWARM_EXPORT_REPO": str(src)}
    r = subprocess.run(["bash", str(REPO / "scripts/export.sh"), str(out)], capture_output=True, text=True, env=env)
    return r, out


def test_export_refuses_malformed_gitleaks_report(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n"})
    r, _ = _export(tmp_path, src, "{not json", rc=0)
    assert r.returncode != 0 and "malformed" in r.stderr


def test_export_refuses_empty_report_with_leak_exit(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n"})
    r, _ = _export(tmp_path, src, "[]", rc=1)
    assert r.returncode != 0 and "empty" in r.stderr


def test_a_private_name_in_a_path_or_a_link_target_is_refused_and_masked(tmp_path):
    src = _repo(tmp_path, {"src/secret-desk-xyz.txt": "public\n"}, [("src/link.txt", "/opt/private/secret-desk-xyz/file")])
    r, _ = _export(tmp_path, src)
    assert r.returncode != 0 and "in src/***************.txt:0" in r.stderr and "in src/link.txt:1" in r.stderr
    assert "secret-desk-xyz" not in r.stderr + r.stdout


def test_a_home_path_an_email_and_a_dead_link_are_refused(tmp_path):
    src = _repo(tmp_path, {"README.md": "[gone](docs/missing.md) [ok](src/a.py) [web](https://example.com/x)\n",
                           "src/a.py": f"p = '/{'home'}/someone/x'\nm = 'someone{'@'}mail.test', 'a.b@example.com'\n"})
    r, _ = _export(tmp_path, src)
    assert r.returncode != 0
    assert sorted(r.stderr.splitlines()) == ["export: dead link in README.md:1", "export: email in src/a.py:2", "export: home path in src/a.py:1"]


def test_a_gitleaks_finding_under_tests_is_refused_too(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n", "tests/test_x.py": "print('ok')\n"})
    r, _ = _export(tmp_path, src, json.dumps([{"File": "tests/test_x.py", "StartLine": 1, "RuleID": "generic-api-key"}]), rc=1)
    assert r.returncode != 0 and "secret (generic-api-key) in tests/test_x.py:1" in r.stderr


A = [str(n) for n in (8, 8, 4, 4)]
plain = lambda text: text.replace("|", "")   # the bar keeps this file itself clean
LOOKS = [(plain(leak), kind) for leak, kind in [
    ("host = 'root@8.8|.4.4'", "network address"),
    ("host = 'ip-8-8|-4-4'", "network address"),
    ("host = 'static.4.4|.8.8.hosting.example'", "network address"),
    ("url = 'http://|134743044/x'", "network address"),
    ("url = 'http://|0x08080404/x'", "network address"),
    ("host = '8.8|.' + '4.4'", "network address"),
    ("host = '.'.join(['8', |'8', |'4', |'4'])", "network address"),
    ("host = '2606:4700:|4700::1111'", "network address"),
    ("peer = '10.0|.0.5'", "network address"),
    ("peer = '010.0|.0.5'", "network address"),
    ("peer = '192.168|.010.001'", "network address"),
    ("peer = '100.101|.102.103'", "network address"),   # a private network between one's own machines
    ("db = 'db1.office.|internal'", "internal host name"),
    ("db = 'box.tail1234.ts|.net'", "internal host name"),
    ("key = '~/.ssh/|corp_key'", "ssh key file name"),
    ("key = HOME / '.ssh|' / 'corp_key'", "ssh key file name"),
    ("key = os.path.join('.ssh|', 'corp_key')", "ssh key file name"),
    ("key = '~/|id_rsa'", "ssh key file name"),
    ("key = '/home/me/|id_ed25519_sk'", "ssh key file name"),
    ("key = 'keys/|id_rsa'", "ssh key file name"),
    ("key = 'x/../|id_rsa'", "ssh key file name"),
    ("key = 'x//|id_rsa'", "ssh key file name"),
    ("run('rm /|id_rsa*')", "ssh key file name"),
    ("mail = 'owner|@example.com.evil.dev'", "email"),
    ("mail = 'someone|@users.noreply.github.com'", "email"),
    ("-----BEGIN| OPENSSH PRIVATE KEY-----\n" + "b3BlbnNzaC1rZXktdjEAAAAA" * 2, "private key"),
]]


def test_a_private_thing_is_known_by_its_look_without_any_config(tmp_path):
    files = {f"{top}/a{i}.py": f"x = 1\n{leak}\n" for i, (leak, _) in enumerate(LOOKS) for top in ("src", "tests")}
    src = _repo(tmp_path, {"README.md": "public\n", **files})
    r, _ = _export(tmp_path, src, conf={})
    missed = [(kind, leak) for i, (leak, kind) in enumerate(LOOKS) for top in ("src", "tests") if f"export: {kind} in {top}/a{i}.py:2\n" not in r.stderr]
    assert r.returncode != 0 and not missed


def test_documentation_addresses_and_plain_names_are_public(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n", "src/a.py": """x = '192.0.2.7 127.0.0.1 2001:db8::1 v1.2.3 169.254.169.254 1.1.1.1 pkg==4.1.2.3 version 4.1.2.3'
y = '~/.ssh/id_ed25519', '12:30:45 a::b', "2026-12-27-1200", 'me@example.com', 'you@box.example.com', 'me@192.0.2.9', 'git@github.com'
z = ["0.30", "9.9"], ["boxes.ssh", "core.pools"], sock.internal(), 'noreply@anthropic.com'
"""})
    r, _ = _export(tmp_path, src, conf={})
    assert r.returncode == 0 and "private names were not checked" in r.stderr, r.stderr


CONF = json.loads(plain(json.dumps({
    "sandbox": {"ssh": {"host": "ssh://me@192.0.2.7:2222/", "key": "~/.ssh/|own_box_key"}},
    "site": {"box_host": "ops@boxhost7", "launcher": "seat-launcher-77", "status": "Night shift by Alex", "org": "acme-holdings", "owners": {"billing-repo": "alex-billing"},
             "own_sessions": ["alexs-"], "retired": {"old-seat-12": "new-seat-13"}, "bus": "~/chat-control-app/bin/cli_of_bus.py"},
    "repos": {"private": ["git@example.com:o/hidden-repo.git"], "extra_private": ["~/w/other-hidden.git/"]},
    "lanes": {"a": {"tool": "opencode", "base_url": "https://api.example.com/v1/accounts/acct9f8e7d6c5b/x", "key": "~/secrets/vendor_nine.key"}},
    "export": {"private": ["zebra project"], "public": ["acme-public"]},
})))
N = (192 << 24) + (2 << 8) + 7   # the configured address as a number


VALUES = [plain(leak) for leak in [
    "192.0.2.7", "ip-192-0-2-7", "static.7.2|.0.192.host.example", str(N), hex(N), f"{N:X}", "'192.0.' + '2.7'", "('192', '0', '2', '7')", "boxhost7",
    "own_box_key", "'own_' 'box_key'", "seat-launcher-77", "night shift by alex", "acme-holdings", "billing-repo", "alex-billing", "alexs-desk", "old-seat-12", "new-seat-13",
    "HOME / 'chat-control-app'", "cli_of_bus.py", "hidden-repo price locks", "other-hidden", "acct9f8e7d6c5b", "secrets/vendor_nine.key", "zebra project",
    "envhost.example", "env-user-9", "/srv/env_folder",
]]


def test_every_value_of_the_private_config_and_the_box_env_is_refused(tmp_path):
    env = plain("BOX_HOST=env-user-9|@envhost.example   # ours\nBOX_DIR=/srv/env_folder\n")
    src = _repo(tmp_path, {"README.md": "public\n", **{f"src/a{i}.py": f"x = 1   # {leak}\n" for i, leak in enumerate(VALUES)}, "scripts/box/box.env": env, "scripts/export.private": "scripts/box/box.env\n"})
    r, _ = _export(tmp_path, src, conf=CONF, strict=True)
    assert r.returncode != 0 and not [leak for i, leak in enumerate(VALUES) if not re.search(rf"private value \(.*\) in src/a{i}\.py:1\n", r.stderr)]
    assert not [leak for leak in VALUES if leak in r.stderr]


def test_a_word_the_user_forbids_is_found_however_short_common_or_wrapped(tmp_path):
    said = {"a.py": "x = 'zq|9'", "b.py": "zq|9_box = 1", "c.py": "# ask ZQ|9-desk", "d.py": "provid|er = 1", "e.txt": "zq|9".replace("|", "")}
    src = _repo(tmp_path, {"README.md": "public\n", "src/ok.py": "x = 'zq91 azq9 providers'\n", **{f"src/{n}": plain(t) + "\n" for n, t in said.items()}})
    (src / "src/e.txt").write_bytes(said["e.txt"].encode("utf-16"))
    subprocess.run(["git", "-C", str(src), "commit", "-qam", "wide"], check=True)
    r, _ = _export(tmp_path, src, conf={"export": {"private": [plain("zq|9"), plain("provid|er")]}}, strict=True)
    assert [line.split(" in ")[1] for line in sorted(r.stderr.splitlines())] == ["src/a.py:1", "src/b.py:1", "src/c.py:1", "src/d.py:1", "src/e.txt:0"], r.stderr


def test_the_same_config_lets_public_text_through(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n", "src/a.py": "x = 'acme-public opencode https://api.example.com/v1 site.launcher sandbox.ssh.host a desk'\ny = 'build a nightly review'\n"})
    conf = {**CONF, "kinds": {"nightly": ["a"]}, "lanes": {"a": {**CONF["lanes"]["a"], "spotlight": {"types": ["build"]}, "note": "nightly"}}}   # job kinds are ordinary words
    r, _ = _export(tmp_path, src, conf=conf, strict=True)
    assert r.returncode == 0, r.stderr


def test_a_publishing_run_needs_the_private_config_and_the_token_scanner(tmp_path):
    src = _repo(tmp_path, {"README.md": "public\n"})
    r, _ = _export(tmp_path, src, conf={}, strict=True)
    assert r.returncode != 0 and "private names were not checked" in r.stderr
    env = "BOX_HOST=envhost.example\n"   # the values of an env file do not stand in for the config
    src = _repo(tmp_path / "env", {"README.md": "public\n", "scripts/box/box.env": env, "scripts/export.private": "scripts/box/box.env\n"})
    r, _ = _export(tmp_path / "env", src, conf={}, strict=True)
    assert r.returncode != 0 and "private names were not checked" in r.stderr
    bare = tmp_path / "bare"
    bare.mkdir()
    for tool in ("bash", "git", "tar", "dirname", "readlink"): (bare / tool).symlink_to(shutil.which(tool))
    (bare / "python3").symlink_to(sys.executable)
    env = {**os.environ, "PATH": str(bare), "SWARM_EXPORT_REPO": str(src)}
    r = subprocess.run(["bash", str(REPO / "scripts/export.sh"), str(tmp_path / "out2")], capture_output=True, text=True, env=env)
    assert r.returncode != 0 and "gitleaks not found" in r.stderr


@pytest.mark.parametrize("rel,text,shown", [
    ("src/" + ".".join(A) + ".txt", "x\n", "src/*******.txt"), ("src/a.png", "\0\1PNG\0" + ".".join(A) + "\0", "src/a.png"),
    ("docs/server.env", "A=1\n", "docs/server.env"), ("tests/fixtures/server.key", "x\n", "tests/fixtures/server.key"), ("examples/x/.env.local", "A=1\n", "examples/x/.env.local"),
])
def test_file_names_binary_files_and_key_files_are_checked(tmp_path, rel, text, shown):
    src = _repo(tmp_path, {"README.md": "public\n", rel: text})
    r, _ = _export(tmp_path, src)
    assert r.returncode != 0 and shown + ":0" in r.stderr, r.stderr


def test_ops_loop_ledger_is_configurable(tmp_path):
    assert plain(".sessions/launcher|-ledger") not in (REPO / "src/swarm/ops_loop.py").read_text()
    assert plain("agent-host|-chat-control") not in (REPO / "src/swarm/ops_loop.py").read_text()
    routing = tmp_path / "routing.json"
    cfg = json.loads((REPO / "examples" / "routing.example.json").read_text())
    cfg["site"]["ledger"] = str(tmp_path / "from-config")
    routing.write_text(json.dumps(cfg))
    env = {**os.environ, "SWARM_LEDGER": str(tmp_path / "from-env"), "SWARM_ROUTING": str(routing),
           "SWARM_ROOT": str(tmp_path / "state"), "SWARM_TEST": "1"}
    out = subprocess.check_output([sys.executable, "-c", "import sys; sys.path.insert(0, 'src'); from swarm import ops_loop; print(ops_loop.LEDGER)"],
                                  cwd=REPO, env=env, text=True).strip()
    assert out == str(tmp_path / "from-env")
    del env["SWARM_LEDGER"]
    out = subprocess.check_output([sys.executable, "-c", "import sys; sys.path.insert(0, 'src'); from swarm import ops_loop; print(ops_loop.LEDGER)"],
                                  cwd=REPO, env=env, text=True).strip()
    assert out == str(tmp_path / "from-config")


def test_a_file_on_the_private_list_never_reaches_the_export(tmp_path):
    listed = "# ours\nnotes/*\ntools.sh   # a comment\ntests/test_ours.py\n"
    src = _repo(tmp_path, {"README.md": "public\n", "scripts/export.sh": "x\n", "scripts/export.private": listed, "tests/test_keep.py": "x = 1\n",
                           "notes/a.txt": "p\n", "tools.sh": "p\n", "tests/test_ours.py": "p\n", "INTERNALS.md": "p\n"})
    r, out = _export(tmp_path, src)
    assert r.returncode == 0, r.stderr
    assert sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()) == ["README.md", "scripts/export.sh", "tests/test_keep.py"]


PRIVATE = ("scripts/box/box.env", "scripts/box/mirror.list", "scripts/box/mirror.ignore", "scripts/box/tools.manifest",
           "DUE.tsv", "night_sweep.sh", "lever_974.py", "CALLERS_1226.md", "INTERNALS.md", "reports/x.md", "align_1222/x.md", "work/x.md")


def test_a_private_file_never_reaches_the_export(tmp_path):
    if not (REPO / "scripts/export.private").exists(): pytest.skip("the public copy does not carry this installation's private list")
    src = _repo(tmp_path, {"README.md": "public\n", "scripts/box/push.sh": "x\n", "scripts/export.sh": "x\n",
                           "scripts/export.private": (REPO / "scripts/export.private").read_text(), **{p: "private\n" for p in PRIVATE}})
    r, out = _export(tmp_path, src, "[]", rc=0)
    assert r.returncode == 0, r.stderr
    assert sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()) == ["README.md", "scripts/box/push.sh", "scripts/export.sh"]


@pytest.mark.parametrize("rel", ["scripts/box/new.env", "box/box.env", "scripts/new.py", "new.py"])
def test_a_path_on_neither_list_stops_the_export(tmp_path, rel):
    src = _repo(tmp_path, {"README.md": "public\n", rel: "x\n"})
    r, out = _export(tmp_path, src)
    assert r.returncode != 0 and f"nor on the private list: {rel}" in r.stderr and not (out / rel).exists()


GATE = bool(os.environ.get("SWARM_REQUIRE_EXPORT_GATE") or os.environ.get("CI"))   # there a missing tool is a failure, not a skip


EXAMPLE = REPO / "examples" / "routing.example.json"


NAMED_AT_START = os.environ.get("SWARM_ROUTING", "")   # read before collection goes on: other modules set it to their own stand-ins


def own_config(named=NAMED_AT_START):
    """The config whose values the export is compared with: the one SWARM_ROUTING named, else this machine's own."""
    if named and not pathlib.Path(named).parent.name.startswith("swarm-test-routing-"):   # conftest's stand-in is nobody's config
        return pathlib.Path(named)
    return pathlib.Path.home() / ".config" / "crss" / "routing.json"


def test_the_config_named_by_swarm_routing_is_the_one_compared(tmp_path):
    assert own_config(str(tmp_path / "routing.json")) == tmp_path / "routing.json"


def test_a_stand_in_that_another_module_sets_later_is_not_compared(tmp_path, monkeypatch):
    before = own_config()
    monkeypatch.setenv("SWARM_ROUTING", str(tmp_path / "routing.json"))
    assert own_config() == before


@pytest.mark.skipif(not GATE and not (shutil.which("gitleaks") and (REPO / ".git").exists()), reason="the export needs gitleaks and a git checkout")
def test_export_head_is_clean(tmp_path):
    """The current HEAD exports cleanly, so a land that would break the public export fails before it lands."""
    out = tmp_path / "out"
    own = own_config()   # with it every private value is compared; without it only the look of things
    private = own.is_file() and own.read_bytes() != EXAMPLE.read_bytes()   # the published example names nothing, so a strict run would refuse it
    env = {**os.environ, "SWARM_EXPORT_REF": "HEAD", "SWARM_EXPORT_REPO": str(REPO), "SWARM_EXPORT_STRICT": "1" if private else "",
           "SWARM_ROUTING": str(own if private else EXAMPLE)}
    r = subprocess.run(["bash", str(REPO / "scripts/export.sh"), str(out)], cwd=REPO, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert (out / "README.md").exists() and not list(out.rglob("*.env")) and not (out / "scripts/export.private").exists()
