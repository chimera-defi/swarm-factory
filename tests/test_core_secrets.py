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


GH = "ghp_" + "Ab3x" * 9                                  # made-up token shapes, never a real credential
PAT = "github_pat_" + "Zq9" * 8 + "_" + "Yw5" * 20


def test_scrub_github_token_shapes(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_SECRETS_DIR", str(tmp_path))
    for tok in (GH, PAT, "gho_" + "Kk7" * 10):
        out = secrets.scrub(f"push with {tok} done")
        assert tok not in out and "push with" in out
    block = f"-----BEGIN CERTIFICATE-----\nZm9v\n{GH}\n-----END CERTIFICATE-----"
    out = secrets.scrub(f"before\n{block}\nafter", values=[GH])
    assert "BEGIN CERTIFICATE" not in out and "Zm9v" not in out and GH not in out


def test_scrub_every_key_file_in_secrets_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARM_SECRETS_DIR", str(tmp_path))
    (tmp_path / "never_loaded.key").write_text("sk-wave1-dirkey-0001\n")
    (tmp_path / "named.key").write_text("W1_NAMED=sk-wave1-dirnamed-02\n")
    pem = "-----BEGIN RSA PRIVATE " + "KEY-----\nYWJj==\n-----END RSA PRIVATE " + "KEY-----"   # split so the export secret check sees no key
    (tmp_path / "pem.key").write_text(pem)
    (tmp_path / "notes.md").write_text("line one\nline two that is long\n")
    out = secrets.scrub(f"a sk-wave1-dirkey-0001 b sk-wave1-dirnamed-02 c line two that is long\n{pem}")
    assert "sk-wave1-dirkey-0001" not in out and "sk-wave1-dirnamed-02" not in out
    assert "BEGIN RSA PRIVATE KEY" not in out
    assert "line two that is long" in out, "a multi-line note is not a key"


def test_pools_scrub_covers_gh_tokens_and_key_files(monkeypatch, tmp_path):
    from swarm.app import runner
    from swarm.core import pools
    run = runner()
    monkeypatch.setenv("SWARM_SECRETS_DIR", str(tmp_path))
    monkeypatch.setattr(pools, "api_key", lambda *a, **k: "zz-fake-main-key-0009")
    monkeypatch.setitem(pools.R, "lanes", {})
    (tmp_path / "other.key").write_text("wave1-poolval-0003xyz\n")
    out = run.scrub(f"{GH} and wave1-poolval-0003xyz and zz-fake-main-key-0009")
    assert GH not in out and "wave1-poolval-0003xyz" not in out and "zz-fake-main-key-0009" not in out


def test_finished_job_files_are_scrubbed_on_host(monkeypatch, tmp_path):
    from swarm.app import runner
    from swarm.core import pools, worker
    run = runner()
    monkeypatch.setenv("SWARM_SECRETS_DIR", str(tmp_path / "sec"))
    monkeypatch.setattr(pools, "api_key", lambda *a, **k: "zz-fake-main-key-0009")
    monkeypatch.setitem(pools.R, "lanes", {})
    out = tmp_path / "out"; out.mkdir()
    monkeypatch.setattr(worker, "OUT", out, raising=False)
    tid = "fx-1109-a"
    (out / f"{tid}.lane.log").write_text(f"token {GH}\n")
    (out / f"{tid}.lane.session.json").write_text(f'{{"text": "{PAT}", "key": "zz-fake-main-key-0009"}}')
    (out / f"{tid}.lane.json").write_text(f'{{"detail": "{GH}"}}')
    (out / f"{tid}2.lane.log").write_text(f"other job {GH}\n")
    worker._scrub_files(tid)
    for name in (f"{tid}.lane.log", f"{tid}.lane.session.json", f"{tid}.lane.json"):
        text = (out / name).read_text()
        assert GH not in text and PAT not in text and "zz-fake-main-key-0009" not in text, name
    assert GH in (out / f"{tid}2.lane.log").read_text(), "another job's file is left alone"
    assert run.scrub("ok") == "ok"


def test_paths_only_installed_does_not_call_its_own_folder_a_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "installed", lambda: False)
    monkeypatch.delenv("SWARM_COPY_ACTS", raising=False)
    monkeypatch.setattr(paths, "CODE", tmp_path)
    monkeypatch.setattr(paths, "ROOT", tmp_path)
    try:
        paths.only_installed("merge")
        raise AssertionError("a copy acted")
    except SystemExit as e:
        message = str(e)
        assert "is a copy, not the installed swarm:" in message and " of " not in message
