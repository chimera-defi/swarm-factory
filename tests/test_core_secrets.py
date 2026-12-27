"""core/paths and core/secrets: where state lives, env:/file: key refs, scrub of plain, base64 and PEM keys.
Run: python3 -m pytest tests/test_core_secrets.py -q"""
import base64
import importlib
import os
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import swarm.core.paths as paths          # noqa: E402
import swarm.core.secrets as secrets      # noqa: E402


def test_paths_state_root_and_tool(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_ROOT", str(tmp_path / "state"))
    assert paths.state_root() == (tmp_path / "state").resolve()
    monkeypatch.delenv("SWARM_ROOT", raising=False)
    assert paths.tool("swarm") == paths.CODE / "swarm"
    assert paths.tool("swarm", root=tmp_path) == tmp_path / "swarm"
    assert paths.CODE.is_dir() and (paths.CODE / "src" / "swarm").is_dir()


def test_paths_only_installed_stops_a_copy(monkeypatch):
    monkeypatch.setattr(paths, "installed", lambda: False)   # the tests also run in the installed checkout
    monkeypatch.delenv("SWARM_COPY_ACTS", raising=False)
    try:
        paths.only_installed("merge")
        raise AssertionError("a copy acted")
    except SystemExit as e:
        assert "is a copy" in str(e)


def test_paths_state_root_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARM_ROOT", raising=False)
    (tmp_path / "STATE_ROOT").write_text(str(tmp_path / "elsewhere"))
    code = tmp_path
    assert paths.state_root(code) == (tmp_path / "elsewhere").resolve()
    assert paths.state_root(tmp_path / "empty") == (tmp_path / "empty").resolve()


def test_get_env_ref(monkeypatch):
    monkeypatch.setenv("W1_TEST_KEY", "sk-wave1-plain")
    assert secrets.get("env:W1_TEST_KEY") == "sk-wave1-plain"
    assert secrets.get("env:W1_TEST_KEY") == "sk-wave1-plain"      # cached, same ref
    monkeypatch.delenv("W1_TEST_KEY", raising=False)
    assert secrets.get("env:W1_TEST_MISSING") is None


def test_get_file_ref(tmp_path, monkeypatch):
    sec = tmp_path / "sec"; sec.mkdir()
    (sec / "raw.key").write_text("sk-wave1-raw==\n")
    (sec / "named.key").write_text("W1_NAME=sk-wave1-named\n")
    (sec / "empty.key").write_text("W1_EMPTY=\n")
    monkeypatch.setenv("SWARM_SECRETS_DIR", str(sec))
    assert secrets.get("file:raw.key") == "sk-wave1-raw=="          # '=' padding kept
    assert secrets.get("file:named.key") == "sk-wave1-named"       # NAME=value unwrapped
    assert secrets.get("file:empty.key") == ""
    assert secrets.get("file:absent.key") is None
    abs_p = tmp_path / "abs.key"; abs_p.write_text("sk-wave1-abs")
    assert secrets.get(f"file:{abs_p}") == "sk-wave1-abs"


def test_get_file_ref_expands_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path)); monkeypatch.setattr(secrets, "_KEYS", {})
    (tmp_path / "k").write_text("tok-home\n")
    assert secrets.get("file:~/k") == "tok-home"


def test_scrub_plain(monkeypatch):
    monkeypatch.setenv("W1_PLAIN", "sk-wave1-plainval")
    secrets.get("env:W1_PLAIN")
    out = secrets.scrub("token sk-wave1-plainval and more")
    assert "sk-wave1-plainval" not in out and "[redacted]" in out


def test_scrub_base64(monkeypatch):
    monkeypatch.setenv("W1_B64", "sk-wave1-b64val")
    secrets.get("env:W1_B64")
    enc = base64.b64encode(b"sk-wave1-b64val").decode()
    out = secrets.scrub(f"auth {enc} end")
    assert enc not in out and "sk-wave1-b64val" not in out
    nopad = enc.rstrip("=")
    out2 = secrets.scrub(f"auth {nopad} end")
    assert nopad not in out2


def test_scrub_pem_block(monkeypatch):
    monkeypatch.setenv("W1_PEMIN", "sk-wave1-inside")
    secrets.get("env:W1_PEMIN")
    block = "-----BEGIN CERTIFICATE-----\nZm9v\nsk-wave1-inside\n-----END CERTIFICATE-----"
    out = secrets.scrub(f"before\n{block}\nafter")
    assert "BEGIN CERTIFICATE" not in out and "sk-wave1-inside" not in out
    pemkey = "-----{0} RSA PRIVATE KEY-----\nYWJj\n-----{1} RSA PRIVATE KEY-----".format("BEGIN", "END")
    monkeypatch.setenv("W1_PEMKEY", pemkey)
    secrets.get("env:W1_PEMKEY")
    out2 = secrets.scrub(f"x\n{pemkey}\ny")
    assert "BEGIN RSA PRIVATE KEY" not in out2 and pemkey not in out2


def test_scrub_keeps_unrelated_pem(tmp_path, monkeypatch):
    monkeypatch.setenv("W1_OTHER", "sk-wave1-other")
    secrets.get("env:W1_OTHER")
    block = "-----BEGIN PUBLIC KEY-----\ncGF5bG9hZA==\n-----END PUBLIC KEY-----"
    out = secrets.scrub(f"keep\n{block}\nend")
    assert "BEGIN PUBLIC KEY" in out


def test_telemetry_scrub_redacts_dotted_key_values():
    from swarm.core import telemetry_parse
    secret = "eyJhbGciOi.eyJzdWIiOi.SflKxwRJ"
    for line in (f"api_key = {secret}", f"token: {secret}", f'{{"secret": "{secret}"}}'):
        assert secret not in telemetry_parse.scrub(line), "a dotted token must not reach telemetry.db"
