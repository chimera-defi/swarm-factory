"""Lever 5 (ASKS 974): the DeepSeek build context pack is built from the job's cwd, armed by a salted job-id hash, capped and off by config."""
import pathlib
import subprocess

from swarm.core import prompt as P

DEEP = {"model": "opencode/deepseek-v4.1-flash"}
NON_DEEP = {"model": "opencode/hy4-flash-free"}


def _tid(share):
    return next(f"job-{i}" for i in range(1000) if P._hash_arm(f"job-{i}", 0.5, P.PACK_SALT) is share)


def _repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    (r / "src").mkdir()
    (r / "src" / "mod.py").write_text("class Widget:\n    pass\n\ndef helper():\n    return 1\n")
    (r / "app.js").write_text("export function run() {}\nconst x = 1\n")
    (r / "package.json").write_text('{"scripts": {"test": "jest"}}')
    for cmd in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                ["add", "-A"], ["commit", "-qm", "add mod and app"]):
        subprocess.run(["git", "-C", str(r), *cmd], check=True, capture_output=True, text=True)
    return r


def test_context_pack_names_layout_test_symbols_and_commits(tmp_path):
    r = _repo(tmp_path)
    brief = "cwd: x\nlane: deepseek\nFix src/mod.py and app.js.\n"
    pack = P.context_pack(brief, str(r))
    assert "src/" in pack and "Top level:" in pack
    assert "Test command: npm test" in pack
    assert "src/mod.py: Widget, helper" in pack
    assert "app.js: run" in pack
    assert "add mod and app" in pack
    assert len(pack) <= P.PACK_CHARS


def test_context_pack_is_empty_without_a_usable_cwd():
    assert P.context_pack("cwd: x\nlane: deepseek\nFix it.\n", None) == ""
    assert P.context_pack("cwd: x\nlane: deepseek\nFix it.\n", "/no/such/dir-974") == ""


def test_context_pack_never_reads_outside_the_job_repo(tmp_path):
    r = _repo(tmp_path)
    secret = tmp_path / "outside.py"
    secret.write_text("def leaked():\n    pass\n")
    brief = f"cwd: x\nlane: deepseek\nFix {secret} and ../outside.py.\n"
    pack = P.context_pack(brief, str(r))
    assert "leaked" not in pack and "outside.py" not in pack


def test_arm_is_deterministic_and_survives_retries():
    on, off = _tid(True), _tid(False)
    assert P._hash_arm(on, 0.5, P.PACK_SALT) and not P._hash_arm(off, 0.5, P.PACK_SALT)
    for suffix in ("-cont", "-retry", "-rq"):
        assert P._hash_arm(on + suffix, 0.5, P.PACK_SALT) == P._hash_arm(on, 0.5, P.PACK_SALT)
    assert P.PACK_SALT == ":974-pack"


def test_wrap_appends_the_pack_only_to_an_armed_deepseek_build(tmp_path, monkeypatch):
    monkeypatch.setattr(P._config, "load", lambda: {})
    r = _repo(tmp_path)
    brief = f"cwd: {r}\nlane: deepseek\nFix src/mod.py.\n"
    on, off = _tid(True), _tid(False)
    armed, _ = P.wrap(on, brief, "build", "deepseek", DEEP, cwd=str(r))
    assert "REPO CONTEXT" in armed and armed.rstrip().endswith("add mod and app")
    assert armed.index("Fix src/mod.py") < armed.index("REPO CONTEXT")   # after the brief
    plain, _ = P.wrap(off, brief, "build", "deepseek", DEEP, cwd=str(r))
    assert "REPO CONTEXT" not in plain
    assert "REPO CONTEXT" not in P.wrap(on, brief, "review", "deepseek", DEEP, cwd=str(r))[0]
    assert "REPO CONTEXT" not in P.wrap(on, brief, "build", "free", NON_DEEP, cwd=str(r))[0]


def test_config_key_turns_the_pack_off(tmp_path, monkeypatch):
    r = _repo(tmp_path)
    brief = f"cwd: {r}\nlane: deepseek\nFix src/mod.py.\n"
    on = _tid(True)
    monkeypatch.setattr(P._config, "load", lambda: {"frames": {"context_pack": False}})
    assert "REPO CONTEXT" not in P.wrap(on, brief, "build", "deepseek", DEEP, cwd=str(r))[0]
    monkeypatch.setattr(P._config, "load", lambda: {})
    assert "REPO CONTEXT" in P.wrap(on, brief, "build", "deepseek", DEEP, cwd=str(r))[0]
