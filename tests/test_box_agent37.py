"""Agent37 box provider: fake API only, and the moved warm pool."""
import base64
import io
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from swarm.boxes import agent37
from swarm.core import settings


@pytest.fixture
def iso(monkeypatch, tmp_path):
    for name, value in (
        ("_KEY", "k"), ("HALT", [""]), ("REFUSED", {"why": "", "until": 0.0, "wait": 0.0}),
        ("_bal", {"at": 0, "usd": 1.0}), ("LIVE", set()), ("SECRET", set()), ("ACTIVE", {}),
        ("POOL", []), ("USES", {}), ("BORN", {}), ("BTYPE", {}), ("REPOS", {}), ("TAINT", set()),
        ("_gone", set()), ("_sweep_sched", {"misses": 0, "next": 0.0, "failed": []}),
        ("HERE", tmp_path), ("_BOXES", tmp_path / ".a37_boxes.json"),
        ("cfg", lambda k: settings.SETTINGS["agent37." + k][0]),
    ):
        monkeypatch.setattr(agent37, name, value)
    return tmp_path


def test_warm_pool_take_release_drain_and_purge(iso, monkeypatch):
    monkeypatch.setattr(agent37, "drs", lambda did, cmd, timeout=60: (0, "<<<ok>>>"))
    deleted = []
    monkeypatch.setattr(agent37, "delete", lambda did: deleted.append(did) or True)
    agent37.release("pa")
    assert [d for d, _ in agent37.POOL] == ["pa"] and not deleted
    assert agent37._pool_take("default") == "pa" and agent37.USES["pa"] == 2
    agent37.release("pa")
    assert agent37._pool_take("vm") == "pa"
    agent37.release("pa")
    assert agent37._pool_take("vm") == "pa"
    agent37.release("pa")
    agent37._pool_drain()
    assert deleted == ["pa"] and agent37.POOL == []

    agent37.POOL.append(("old", 0.0))
    agent37._pool_purge()
    assert deleted[-1] == "old" and agent37.POOL == []


def test_pool_release_clears_the_result_archive(iso, monkeypatch):
    seen = []
    monkeypatch.setattr(agent37, "drs", lambda did, cmd, timeout=60: seen.append(cmd) or (0, "<<<ok>>>"))
    monkeypatch.setattr(agent37, "delete", lambda did: True)
    agent37.release("rec")
    assert seen and "/tmp/*.both.tar" in seen[-1] and "/tmp/*.patch" in seen[-1] and "/tmp/*.files.tgz" not in seen[-1]


def test_delete_calls_the_service_and_frees_the_box(iso, monkeypatch):
    """req-verify-8: delete must reach the service and drop the box's marks."""
    calls = []
    monkeypatch.setattr(agent37, "_call", lambda method, url, *a, **k: calls.append((method, url)) or (200, {}))
    monkeypatch.setattr(agent37, "_event", lambda *a, **k: None)
    agent37.LIVE.add("box-1"); agent37.SECRET.add("box-1"); agent37.ACTIVE["box-1"] = 1; agent37.BTYPE["box-1"] = "vm"; agent37.REPOS["box-1"] = "r"; agent37.TAINT.add("box-1")
    assert agent37.delete("box-1") is True
    assert calls and calls[0][0] == "DELETE" and "box-1" in calls[0][1]
    for attr in ("LIVE", "SECRET", "TAINT"): assert "box-1" not in getattr(agent37, attr)
    assert "box-1" not in agent37.ACTIVE and "box-1" not in agent37.BTYPE and "box-1" not in agent37.REPOS


def test_put_uploads_small_data_byte_count_verified(iso, monkeypatch):
    """req-verify-8: put must land the bytes and verify the count, or say False."""
    answers = iter(["3"] * 3)
    monkeypatch.setattr(agent37, "drs", lambda did, cmd, timeout=60: (0, next(answers)))
    monkeypatch.setattr(agent37, "touch", lambda did: None)
    assert agent37.put("box-1", "/tmp/x.bin", b"abc") is True
    answers = iter(["2"] * 6)
    assert agent37.put("box-1", "/tmp/x.bin", b"abc") is False, "a wrong byte count must fail the upload"


def test_sweep_deletes_only_old_boxes_this_process_does_not_own(iso, monkeypatch):
    now = time.time()
    boxes = [{"id": "orphan", "created": now - 7200}, {"id": "mine", "created": now - 7200}, {"id": "young", "created": now}]
    monkeypatch.setattr(agent37, "_call", lambda method, url, *a, **k: (200, {"data": boxes}))
    deleted = []
    monkeypatch.setattr(agent37, "delete", lambda did: deleted.append(did) or True)
    agent37.LIVE.add("mine")
    assert agent37.sweep(3600) == ["orphan"] and deleted == ["orphan"]


@pytest.mark.parametrize("repo, private", [("secret.git", True), ("", False)])
def test_a_warm_box_that_held_private_or_unknown_code_never_serves_a_public_only_lane(iso, monkeypatch, repo, private):
    monkeypatch.setattr(agent37, "drs", lambda did, cmd, timeout=60: (0, "ok hit"))
    monkeypatch.setattr(agent37, "HALT", [""])
    agent37.LIVE.add("used")
    agent37.POOL.append(("used", time.time()))
    assert agent37.create("job", repo=repo, private=private) == "used"
    agent37.POOL.append(("used", time.time()))
    agent37.REPOS.clear()
    agent37.TAINT.clear()
    agent37.LIVE.clear()
    agent37.POOL.clear()
    agent37._load()
    assert "used" in agent37.TAINT, "the mark survives a restart"
    assert agent37._pool_take("vm", public_only=True) is None


def test_a_download_survives_an_empty_reply_from_a_busy_box(monkeypatch):
    replies = ["", "8:aGVsbG8="]
    monkeypatch.setattr(agent37, "drs", lambda *a, **k: (0, replies.pop(0)))
    assert agent37.get("box", "/tmp/x.patch") == b"hello"
    monkeypatch.setattr(agent37, "drs", lambda *a, **k: (0, ""))
    with pytest.raises(RuntimeError, match="download of /tmp/x.patch after 3 tries"):
        agent37.get("box", "/tmp/x.patch")


def test_a37_busy_billed_rows_reports_hours_and_unknown_without_coverage(tmp_path, monkeypatch):
    import datetime as dt
    from swarm.core import telemetry_boxes as tb
    monkeypatch.setattr(tb, "_T", {"ROOT": tmp_path, "db_path": lambda r: pathlib.Path(r) / "telemetry.db"})
    now = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.timezone.utc)
    rows = tb.a37_busy_billed_rows(tmp_path, now)
    assert len(rows) == 1 and rows[0]["billed_box_hours"] == "unknown" and rows[0]["busy_box_hours"] == "unknown"
    (tmp_path / "A37_BOXES.tsv").write_text(
        "2026-12-24T00:00:00Z\tcoverage\t-\n"
        "2026-12-24T00:00:00Z\tcreate\tb1\n"
        "2026-12-24T02:00:00Z\tdelete\tb1\n"
    )
    rows2 = tb.a37_busy_billed_rows(tmp_path, now)
    assert rows2[0]["boxes"] == "1" and rows2[0]["billed_box_hours"] == "2.00"


def _repo_with(tmp_path, size):
    import subprocess
    repo = tmp_path / "r"; repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    (repo / "f").write_bytes(b"x" * size)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "b"], check=True, capture_output=True)
    return repo


def test_box_type_ships_a_tree_over_the_threshold_on_a_vm_whatever_the_kind(iso, monkeypatch, tmp_path):
    monkeypatch.setattr(agent37, "cfg", lambda k: 1024 if k == "big_tree_bytes" else settings.SETTINGS["agent37." + k][0])
    big = _repo_with(tmp_path, 2048)
    small = _repo_with(tmp_path / "s", 10)
    for job_id, brief in (("rv-1", "review only"), ("hunt-repo-20260101", "scan it"), ("doc-1", "docs"), ("job-1", "build")):
        assert agent37.box_type(job_id, brief, "", big) == "vm", job_id
    assert agent37.box_type("rv-1", "review only", "", small) == "default"
    assert agent37.box_type("job-1", "build", "", small) == "vm"


def test_drs_records_the_real_exit_code_and_diags_a_dead_or_markerless_end(monkeypatch):
    calls = []
    def fake(did, cmd, timeout=60, env=None):
        calls.append(cmd)
        if len(calls) == 1: return {"stdout": "", "exit_code": 137}
        return {"stdout": "Filesystem 1G\nfree-m 1", "exit_code": 0}
    monkeypatch.setattr(agent37, "_exec_response", fake)
    code, text = agent37.drs("box", "setup", 300)
    assert code == 137 and calls[-1] == "df -h; free -m" and "Filesystem" in text
    calls.clear()
    def ok(did, cmd, timeout=60, env=None):
        calls.append(cmd)
        return {"stdout": "<<<ok>>>", "exit_code": 0}
    monkeypatch.setattr(agent37, "_exec_response", ok)
    assert agent37.drs("box", "echo", 300) == (0, "ok") and len(calls) == 1
    monkeypatch.setattr(agent37, "_exec", lambda did, cmd, timeout: "<<<137>>>")
    assert agent37._bg_code("box", "/tmp/bg1") == 137
    monkeypatch.setattr(agent37, "_exec", lambda did, cmd, timeout: "<<<124>>>")
    assert agent37._bg_code("box", "/tmp/bg1") == 124


def test_opencode_watchdog_kills_a_live_but_idle_child(monkeypatch, tmp_path):
    """A run whose only child is idle (a stalled tool) is progress only while that child consumes CPU: the watchdog must kill it at the stall window with its output, not let it burn the box time limit to an empty log."""
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    fake = home / ".local" / "bin" / "opencode"
    fake.write_text('#!/bin/sh\necho "> build · fake"\nsleep 300 &\nwait\n')
    fake.chmod(0o755)
    monkeypatch.setattr(agent37, "OC_TMP", str(tmp_path))
    monkeypatch.setattr(agent37, "POLL_S", 1)
    cmd = agent37.opencode_cmd("opencode/fake", "Do it.\n", stall=2, keyed=True)
    t0 = time.time()
    r = subprocess.run(["bash", "-c", cmd], env=dict(os.environ, HOME=str(home)), capture_output=True, text=True, timeout=25)
    dt = time.time() - t0
    assert r.returncode == 124, (r.returncode, r.stdout, r.stderr)
    assert "stalled-no-output" in r.stdout and "> build · fake" in r.stdout, (r.stdout, r.stderr)
    assert dt < 15, f"waited {dt:.1f}s instead of killing the idle-child stall"


def test_opencode_watchdog_spares_small_but_growing_output(monkeypatch, tmp_path):
    """Output that stays under 400 bytes while it keeps growing is progress: the watchdog must not count it as a stall, or a quiet run is killed with rc=124 and filed job_timeout."""
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    fake = home / ".local" / "bin" / "opencode"
    fake.write_text('#!/bin/sh\necho "> quiet"\ni=0\nwhile [ $i -lt 8 ]; do echo "tick $i"; i=$((i+1)); sleep 1; done\nexit 0\n')
    fake.chmod(0o755)
    monkeypatch.setattr(agent37, "OC_TMP", str(tmp_path))
    monkeypatch.setattr(agent37, "POLL_S", 1)
    cmd = agent37.opencode_cmd("opencode/fake", "Do it.\n", stall=2, keyed=True)
    t0 = time.time()
    r = subprocess.run(["bash", "-c", cmd], env=dict(os.environ, HOME=str(home)), capture_output=True, text=True, timeout=30)
    dt = time.time() - t0
    assert r.returncode == 0, (r.returncode, r.stdout[-300:], r.stderr[-300:])
    assert "tick 7" in r.stdout and "stalled-no-output" not in r.stdout, (r.stdout, r.stderr)
    assert dt < 25, f"waited {dt:.1f}s"


def test_manifest_boot_uses_the_job_uv_cache():
    boot = agent37.manifest_boot(".")
    assert f"UV_CACHE_DIR={agent37.UV_CACHE_DIR}" in boot
    assert agent37.UV_CACHE_DIR == "$HOME/.cache/uv"


def test_a_make_run_command_boots_make_onto_the_box():
    cmd = "uv run --frozen make test"
    assert "make" in agent37.kinds(cmd)
    boot = agent37.BOOTS["make"]
    assert "command -v make" in boot and "apt-get install -y -qq make" in boot
    from swarm.boxes import ssh as ssh_box
    assert ssh_box.BOOTS is agent37.BOOTS and "make" in ssh_box.BOOTS


def test_pin_only_boot_keeps_the_interpreters_site_packages(tmp_path):
    (tmp_path / ".python-version").write_text(sys._base_executable)
    boot = agent37.manifest_boot(".").replace("/tmp/manifest.log", "manifest.log")
    subprocess.run(["bash", "-c", boot], cwd=tmp_path, check=True)
    probe = "import site, sys; assert sys.prefix != sys.base_prefix; assert sys.base_prefix in site.PREFIXES"
    subprocess.run([".venv/bin/python3", "-c", probe], cwd=tmp_path, check=True)


def test_cleanup_logs_a_delete_failure_without_raising(iso, monkeypatch, caplog):
    monkeypatch.setattr(agent37, "_KEY", "SEKRET")
    monkeypatch.setattr(agent37, "delete", lambda did: (_ for _ in ()).throw(RuntimeError("delete boom SEKRET")))
    agent37.LIVE.add("box-1")
    with caplog.at_level(logging.DEBUG, logger="swarm.boxes.agent37"):
        agent37.cleanup()
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "cleanup delete failed did=box-1: RuntimeError" in msg and "SEKRET" not in msg


def test_create_logs_cleanup_failure_and_raises_the_original_error(iso, monkeypatch, caplog):
    monkeypatch.setattr(agent37, "_KEY", "SEKRET")
    monkeypatch.setattr(agent37, "_call", lambda method, url, *a, **k: (201, {"id": "box-1", "status": "failed"}))
    monkeypatch.setattr(agent37, "delete", lambda did: (_ for _ in ()).throw(RuntimeError("delete boom SEKRET")))
    monkeypatch.setattr(agent37, "alert", lambda text: None)
    with caplog.at_level(logging.DEBUG, logger="swarm.boxes.agent37"):
        with pytest.raises(RuntimeError, match="instance box-1 failed"):
            agent37.create("job-1", btype="vm")
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "failed-create delete failed did=box-1: RuntimeError" in msg and "SEKRET" not in msg


def test_upload_logs_receiver_cleanup_failure_and_returns(iso, monkeypatch, caplog):
    monkeypatch.setattr(agent37, "_KEY", "SEKRET")
    calls = []

    def drs(did, cmd, timeout=60, **kw):
        calls.append(cmd)
        if len(calls) == 2: raise RuntimeError("cleanup boom SEKRET")
        return 0, "<<<>>>"

    monkeypatch.setattr(agent37, "drs", drs)
    monkeypatch.setattr(agent37, "_pace", lambda api: None)
    monkeypatch.setattr(agent37, "http", lambda *a, **k: (200, b""))
    with caplog.at_level(logging.DEBUG, logger="swarm.boxes.agent37"):
        assert agent37._upload("box-1", "/tmp/f", io.BytesIO(b"abc"), 3) == ""
    assert len(calls) == 2
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "upload receiver cleanup failed did=box-1: RuntimeError" in msg and "SEKRET" not in msg


def test_pool_take_logs_probe_and_delete_failure(iso, monkeypatch, caplog):
    agent37.POOL.append(("bad", time.time()))
    monkeypatch.setattr(agent37, "drs", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("probe boom")))
    monkeypatch.setattr(agent37, "delete", lambda did: (_ for _ in ()).throw(ValueError("delete boom")))
    with caplog.at_level(logging.DEBUG, logger="swarm.boxes.agent37"):
        assert agent37._pool_take("vm") is None
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "pool take probe failed did=bad: RuntimeError" in msg
    assert "pool take delete failed did=bad: ValueError" in msg


def test_load_logs_secret_box_delete_failure_and_keeps_adopting(iso, monkeypatch, caplog):
    agent37._BOXES.write_text(json.dumps({"secret": [1.0, 1, 1], "warm": [1.0, 1, 0, "vm", [], 0]}))
    monkeypatch.setattr(agent37, "delete", lambda did: (_ for _ in ()).throw(RuntimeError("delete boom")))
    with caplog.at_level(logging.DEBUG, logger="swarm.boxes.agent37"):
        agent37._load()
    assert "warm" in agent37.LIVE and [d for d, _ in agent37.POOL] == ["warm"]
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "stale keyed box delete failed did=secret: RuntimeError" in msg


def test_load_pool_trim_logs_delete_failure(iso, monkeypatch, caplog):
    agent37._BOXES.write_text(json.dumps({"warm": [1.0, 1, 0, "vm", [], 0]}))
    monkeypatch.setattr(agent37, "cfg", lambda k: 0 if k == "pool_max" else settings.SETTINGS["agent37." + k][0])
    monkeypatch.setattr(agent37, "delete", lambda did: (_ for _ in ()).throw(RuntimeError("trim boom")))
    with caplog.at_level(logging.DEBUG, logger="swarm.boxes.agent37"):
        agent37._load()
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "pool trim delete failed did=warm: RuntimeError" in msg


def test_load_leaves_a_box_held_by_another_live_process_alone(iso, monkeypatch):
    """A runner restart never adopts or deletes a box another live process (the merge train) is testing on."""
    dead = subprocess.Popen(["true"]); dead.wait()
    agent37._BOXES.write_text(json.dumps({
        "held": [1.0, 1, 0, "vm", ["r"], 0, os.getppid()],
        "held-secret": [1.0, 1, 1, "vm", [], 0, os.getppid()],
        "orphan": [1.0, 1, 0, "vm", ["r"], 0, dead.pid],
    }))
    deleted = []
    monkeypatch.setattr(agent37, "delete", lambda did: deleted.append(did) or True)
    agent37._load()
    assert [d for d, _ in agent37.POOL] == ["orphan"] and "orphan" in agent37.LIVE
    assert "held" not in agent37.LIVE and "held-secret" not in agent37.LIVE
    assert not deleted, "a live holder's box is left for that holder to release or delete"


def test_save_records_the_holding_process_pid(iso):
    agent37.LIVE.add("mine")
    agent37.BORN["mine"] = 1.0
    agent37._save()
    assert json.loads(agent37._BOXES.read_text())["mine"][6] == os.getpid()


def _fake_drs(answers):
    """drs fake answering by command prefix; unknown commands raise."""
    def f(did, cmd, timeout=60, env=None):
        for pat, out in answers:
            if re.search(pat, cmd):
                return 0, out(cmd) if callable(out) else out
        raise AssertionError("unexpected box command: " + cmd[:80])
    return f


def test_a_big_result_download_moves_over_the_box_port(monkeypatch, iso):
    data = bytes(range(256)) * 400
    want = len(data)
    b64len = len(base64.b64encode(data).decode())
    assert b64len > agent37.CHUNK and want > agent37.DIRECT
    got_ranges = []
    status_lines = []

    def http(method, url, data=None, headers=None, timeout=60, opener=None):
        assert method == "GET" and url == f"https://box-1-{agent37.PORT}.agent37.app/"
        rng = headers["Range"]
        a, _, b = rng[6:].partition("-")
        start, end = int(a), int(b)
        got_ranges.append((start, end))
        return 206, data_whole[start:end + 1]

    data_whole = data
    monkeypatch.setattr(agent37, "http", http)
    monkeypatch.setattr(agent37, "_status_dl", lambda did, path, nbytes: status_lines.append((did, path, nbytes)))
    monkeypatch.setattr(agent37, "touch", lambda did: None)
    monkeypatch.setattr(agent37, "_pace", lambda api: None)
    answers = [
        (r"^base64 -w0", f"{b64len}:"),
        (r"^printf '<<<%s>>>' \$\(wc -c < ", str(want)),
        (r"nohup python3 /tmp/sx\.py", ""),
        (r"rm -f /tmp/sx\.py", ""),
        (r"^rm -f .*\.b64", ""),
    ]
    monkeypatch.setattr(agent37, "drs", _fake_drs(answers))
    assert agent37.get("box-1", "/tmp/big.res") == data
    assert got_ranges == [(0, want - 1)], got_ranges
    assert status_lines and status_lines[0][2] == want


def test_a_big_download_falls_back_to_chunked_exec_when_the_port_fails(monkeypatch, iso):
    data = bytes(range(256)) * 400
    want = len(data)
    b64 = base64.b64encode(data).decode()
    b64len = len(b64)
    monkeypatch.setattr(agent37, "http", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("port down")))
    monkeypatch.setattr(agent37, "_status_dl", lambda did, path, nbytes: None)
    monkeypatch.setattr(agent37, "touch", lambda did: None)
    monkeypatch.setattr(agent37, "_pace", lambda api: None)
    chunks = {"sent": []}

    def tail(cmd):
        m = re.search(r"tail -c \+(\d+)", cmd)
        i = int(m.group(1)) - 1
        chunks["sent"].append(i)
        return b64[i:i + agent37.CHUNK]
    answers = [
        (r"^base64 -w0", f"{b64len}:"),
        (r"^printf '<<<%s>>>' \$\(wc -c < ", str(want)),
        (r"nohup python3 /tmp/sx\.py", ""),
        (r"rm -f /tmp/sx\.py", ""),
        (r"tail -c", tail),
        (r"rm -f .*\.b64", ""),
    ]
    monkeypatch.setattr(agent37, "drs", _fake_drs(answers))
    assert agent37.get("box-1", "/tmp/big.res") == data
    assert chunks["sent"] == list(range(0, b64len, agent37.CHUNK))


def test_create_maps_other_characters_in_the_idempotency_key(iso, monkeypatch):
    seen = []
    def fake_call(method, url, headers=None, body=None, *a, **k):
        seen.append(headers["Idempotency-Key"])
        return 200, {"id": "box-1", "status": "running"}
    monkeypatch.setattr(agent37, "_call", fake_call)
    monkeypatch.setattr(agent37, "_event", lambda *a, **k: None)
    monkeypatch.setattr(agent37, "_save", lambda *a, **k: None)
    monkeypatch.setattr(agent37, "step", lambda *a, **k: None)
    monkeypatch.setattr(agent37, "reset_steps", lambda *a, **k: None)
    assert agent37.create("rv-hunt-retry-t123113.brief", btype="vm") == "box-1"
    assert seen and re.fullmatch(r"[A-Za-z0-9_-]{1,255}", seen[0]), seen
