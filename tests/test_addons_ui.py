import http.client
import json
import os
import pathlib
import socket
import threading
import time
import urllib.request

import pytest

from swarm.addons import ui
from swarm.core import brief, history, secrets
from swarm.core.landing import state as landing_state


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(ui._config, "load", lambda: {"lanes": {"alpha": {"cap": 2}}})
    srv = ui.serve(tmp_path, port=0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    try:
        yield srv, srv.server_address[1], tmp_path
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def _get(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
        return r.status, r.headers.get("Content-Type", ""), r.read().decode()


def _populate(root):
    for d, tid in (("queue", "q1"), ("taken", "t1"), ("done", "d1")):
        dpath = root / d
        dpath.mkdir(parents=True, exist_ok=True)
        (dpath / f"{tid}.md").write_text(f"cwd: /tmp\nlane: alpha\nby: tester\n\ntask for {tid}\n")
    (root / "out").mkdir()
    (root / "out" / "t1.alpha.log").write_text("line one\nline two\nline three\n")
    (root / "STATUS.tsv").write_text(
        f"{history.ts_stamp()}\talpha\td1\tok\tall good\n"
        f"{history.ts_stamp()}\talpha\tt1\tstart\tstarting\n")
    landing_state.ready_path(root).write_text("repo\tbr\tc\td\te\tREADY\n")
    landing_state.train_path(root).write_text(json.dumps({"branches": {"lane/br-swarm": {"state": "merged"}}}))
    (root / "work_disk.txt").write_text("work 1.2 GB (cap 20 GB): top by origin: repo\n")


def test_loopback_binding_and_refusal(tmp_path):
    srv = ui.serve(tmp_path, port=0)
    try:
        assert srv.server_address[0] == "127.0.0.1"
    finally:
        srv.server_close()
    with pytest.raises(ValueError):
        ui.serve(tmp_path, host="0.0.0.0", port=0)
    srv = ui.serve(tmp_path, host="0.0.0.0", port=0, allow_remote=True)
    srv.server_close()


def test_snapshot_populated_and_empty(server, tmp_path, monkeypatch):
    srv, port, _ = server
    _populate(tmp_path)
    st, ctype, body = _get(port, "/api/snapshot")
    snap = json.loads(body)
    assert st == 200 and "application/json" in ctype
    assert snap["counts"] == {"queue": 1, "taken": 1, "done": 1, "dropped": 0}
    assert snap["lanes"]["alpha"]["run"] == 1 and snap["lanes"]["alpha"]["cap"] == 2
    assert snap["lanes"]["alpha"]["ok"] == 1
    assert snap["landing"] == {"total": 1, "states": {"merged": 1}, "ready": 1}
    assert "work 1.2 GB" in snap["disk"]["work"]
    assert any(r["job"] == "d1" and r["status"] == "ok" for r in snap["recent"])
    assert {j["id"] for j in snap["jobs"]} == {"q1", "t1", "d1"}

    monkeypatch.setattr(ui._config, "load", lambda: {})
    empty = tmp_path / "empty"
    empty.mkdir()
    srv2 = ui.serve(empty, port=0)
    t2 = threading.Thread(target=srv2.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t2.start()
    try:
        st2, _, body2 = _get(srv2.server_address[1], "/api/snapshot")
    finally:
        srv2.shutdown()
        srv2.server_close()
        t2.join(timeout=3)
    assert st2 == 200
    snap2 = json.loads(body2)
    assert snap2["counts"] == {"queue": 0, "taken": 0, "done": 0, "dropped": 0}
    assert snap2["jobs"] == [] and snap2["recent"] == [] and snap2["landing"]["total"] == 0
    assert ui.snapshot(empty)["counts"]["done"] == 0


def test_job_detail_and_path_traversal(server, tmp_path):
    srv, port, _ = server
    _populate(tmp_path)
    st, _, body = _get(port, "/api/job/t1")
    job = json.loads(body)
    assert st == 200 and job["headers"]["lane"] == "alpha"
    assert job["state"] == "running"
    assert job["log"]["tail"] == ["line one", "line two", "line three"]

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    for bad in ("/api/job/..", "/api/job/%2e%2e", "/api/job/../STATUS.tsv", "/api/job/a/b"):
        conn.request("GET", bad)
        r = conn.getresponse()
        r.read()
        assert r.status in (400, 404), (bad, r.status)
    conn.close()
    with pytest.raises(ValueError):
        ui.job_detail(tmp_path, "..")
    with pytest.raises(ValueError):
        ui.job_detail(tmp_path, "../STATUS.tsv")


def test_secret_scrubbing(server, tmp_path, monkeypatch):
    srv, port, _ = server
    secret = "ui-test-secret-value-987654"
    monkeypatch.setenv("UI_TEST_SECRET_REF", secret)
    secrets.get("env:UI_TEST_SECRET_REF")
    try:
        _populate(tmp_path)
        with open(tmp_path / "STATUS.tsv", "a") as fh:
            fh.write(f"{history.ts_stamp()}\talpha\tt1\tok\tused {secret}\n")
        with open(tmp_path / "out" / "t1.alpha.log", "a") as fh:
            fh.write(f"token={secret}\n")
        _, _, snap_body = _get(port, "/api/snapshot")
        _, _, job_body = _get(port, "/api/job/t1")
        assert secret not in snap_body and "[redacted]" in snap_body
        assert secret not in job_body and "[redacted]" in job_body
    finally:
        secrets._KEYS.pop("env:UI_TEST_SECRET_REF", None)


def test_running_job_shows_the_lane_it_started_on_and_newest_done_first(tmp_path, monkeypatch):
    monkeypatch.setattr(ui._config, "load", lambda: {})
    for d, tid in (("queue", "a-wait"), ("taken", "z-run"), ("done", "a-old"), ("done", "b-new")):
        (tmp_path / d).mkdir(exist_ok=True)
        (tmp_path / d / f"{tid}.md").write_text("cwd: /tmp\nlane: any\n\ntask\n")
    now = time.time()
    rows = ((300, "beta", "a-old", "ok"), (200, "beta", "b-new", "ok"), (100, "alpha", "z-run", "start"))
    (tmp_path / "STATUS.tsv").write_text("".join(
        time.strftime(f"%H:%MZ\t{lane}\t{tid}\t{status}\t%Y-%m-%dT%H:%MZ\n", time.gmtime(now - ago))
        for ago, lane, tid, status in rows))
    snap = ui.snapshot(tmp_path, now=now)
    assert [(j["id"], j["lane"]) for j in snap["jobs"]] == [
        ("z-run", "alpha"), ("a-wait", "any"), ("b-new", "beta"), ("a-old", "beta")]
    assert snap["lanes"]["alpha"]["run"] == 1 and snap["lanes"]["any"]["run"] == 0


def test_html_dashboard_and_sse(server):
    srv, port, _ = server
    st, ctype, body = _get(port, "/")
    assert st == 200 and "text/html" in ctype
    assert "Swarm observatory" in body and "/api/events" in body and "/api/snapshot" in body
    assert "<style>" in body and "<script>" in body
    assert "http://" not in body and "https://" not in body

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/api/events")
    r = conn.getresponse()
    assert r.status == 200 and "text/event-stream" in r.getheader("Content-Type", "")
    chunk = r.read1(4096).decode()
    if "\n\n" not in chunk:
        chunk += r.read1(4096).decode()
    assert "event: snapshot" in chunk and '"counts"' in chunk
    conn.close()



def build_large_root(root):
    """The brief's synthetic scale: 60,000 STATUS rows, 20,000 done, 250 queued and 40 taken."""
    root = pathlib.Path(root)
    for name in ("queue", "taken", "done", "live", "work/filler"):
        (root / name).mkdir(parents=True, exist_ok=True)
    for i in range(20000):
        lane = "alpha" if i % 2 else "beta"
        (root / "done" / f"d{i:05d}.md").write_text(f"cwd: /tmp\nlane: {lane}\nby: bench\n\ndone task\n")
    for i in range(250):
        lane = "alpha" if i % 2 else "beta"
        (root / "queue" / f"q{i:03d}.md").write_text(f"cwd: /tmp\nlane: {lane}\nby: bench\n\nqueue task\n")
    started = time.time() - 120
    for i in range(40):
        lane = "alpha" if i % 2 else "beta"
        (root / "taken" / f"t{i:03d}.md").write_text(f"cwd: /tmp\nlane: {lane}\nby: bench\n\ntaken task\n")
        (root / "live" / f"t{i:03d}.start").write_text(str(started))
    (root / "work/filler/blob").write_text("x" * 1024)
    now = time.time()
    def iso(ep):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ep))
    with open(root / "STATUS.tsv", "w") as fh:
        old0 = now - 4 * 86400 - 3600
        for i in range(59000):
            lane = ("alpha", "beta", "gamma")[i % 3]
            status = ("ok", "fail rc=1", "stopped", "reviewed")[i % 4]
            fh.write(f"{iso(old0 + i)}\t{lane}\td{i:05d}\t{status}\tbench detail\n")
        recent0 = now - 12 * 3600
        for i in range(1000):
            lane = ("alpha", "beta")[i % 2]
            status = ("ok", "fail rc=1", "stopped", "reviewed")[i % 4]
            fh.write(f"{iso(recent0 + i * 30)}\t{lane}\tr{i:05d}\t{status}\tbench detail\n")
    (root / "work_disk.txt").write_text("work 60.0 GB (cap 150 GB, hold at 180 GB): top by origin: bench 60.0 GB (measured 27 Dec 10:00Z)\n")
    return root


def test_large_synthetic_root_snapshot_is_fast_and_never_lists_work(tmp_path, monkeypatch):
    root = build_large_root(tmp_path / "large")
    work = (root / "work").resolve()

    def touches_work(path):
        try:
            p = pathlib.Path(os.fspath(path))
        except (TypeError, ValueError):
            return False
        return p == work or work in p.parents

    real_scandir, real_listdir, real_walk = os.scandir, os.listdir, os.walk
    def scandir(path="."):
        if touches_work(path):
            raise AssertionError("work/ was listed")
        return real_scandir(path)
    def listdir(path="."):
        if touches_work(path):
            raise AssertionError("work/ was listed")
        return real_listdir(path)
    def walk(top, *args, **kwargs):
        if touches_work(top):
            raise AssertionError("work/ was listed")
        return real_walk(top, *args, **kwargs)
    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(os, "walk", walk)
    monkeypatch.setattr(ui._config, "load", lambda: {"lanes": {"alpha": {"cap": 4}, "beta": {"cap": 2}, "gamma": {"cap": 1}}})

    start = time.perf_counter()
    snap = ui.snapshot(root)
    elapsed = time.perf_counter() - start
    assert elapsed < 3.0, f"snapshot took {elapsed:.3f}s"
    assert snap["counts"] == {"queue": 250, "taken": 40, "done": 20000, "dropped": 0}
    assert len(snap["jobs"]) == ui.RECENT_JOBS
    assert len(snap["recent"]) == ui.RECENT_ROWS
    assert "work 60.0 GB" in snap["disk"]["work"]


def test_refresher_never_runs_faster_than_five_seconds(tmp_path):
    assert ui.SnapshotService(tmp_path, interval_s=0.5).interval_s == 5.0
    assert ui.SnapshotService(tmp_path).interval_s == ui.REFRESH_S == 5.0
    assert ui.SnapshotService(tmp_path).running is False


def test_host_header_must_be_loopback_or_the_configured_host(server):
    srv, port, _ = server

    def get_with_host(value):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.putrequest("GET", "/", skip_host=True)
        if value is not None:
            conn.putheader("Host", value)
        conn.endheaders()
        r = conn.getresponse()
        body = r.read().decode()
        conn.close()
        return r.status, body

    assert get_with_host(f"127.0.0.1:{port}")[0] == 200
    assert get_with_host(f"localhost:{port}")[0] == 200
    for bad in (f"evil.example:{port}", "127.0.0.1.evil.example", None):
        status, body = get_with_host(bad)
        assert status == 403 and "Swarm observatory" not in body
    assert ui._host_allowed("[::1]:" + str(port), "127.0.0.1")
    assert ui._host_allowed("example.com:" + str(port), "example.com")
    assert not ui._host_allowed("other.example:" + str(port), "example.com")


def test_snapshot_service_shares_one_computation_and_goes_idle(tmp_path, monkeypatch):
    _populate(tmp_path)
    monkeypatch.setattr(ui, "MIN_REFRESH_S", 0.01)
    monkeypatch.setattr(ui._config, "load", lambda: {"lanes": {"alpha": {"cap": 2}}})
    real_snapshot = ui.snapshot
    calls = 0
    def counted(root=None, now=None):
        nonlocal calls
        calls += 1
        return real_snapshot(root, now=now)
    monkeypatch.setattr(ui, "snapshot", counted)

    svc = ui.SnapshotService(tmp_path, interval_s=0.03, idle_s=0.12)
    try:
        assert not svc.running
        payload, version = svc.ask()
        assert payload and version == 0 and svc.running
        first = calls
        assert svc.ask() == (payload, version)
        assert calls == first, "a second client recomputed instead of using the shared snapshot"
        deadline = time.time() + 0.3
        while calls < first + 2 and time.time() < deadline:
            time.sleep(0.01)
        assert calls >= first + 2, "the background refresher did not refresh while a client was active"

        time.sleep(0.25)
        quiet = calls
        time.sleep(0.08)
        assert calls == quiet, "the refresher kept computing after clients went idle"
        payload2, version2 = svc.ask()
        assert payload2 and version2 >= version
    finally:
        svc.close()


def test_unchanged_snapshot_is_sent_once_on_sse(tmp_path, monkeypatch):
    monkeypatch.setattr(ui._config, "load", lambda: {"lanes": {"alpha": {"cap": 2}}})
    monkeypatch.setattr(ui, "MIN_REFRESH_S", 0.01)
    srv = ui.serve(tmp_path, port=0, refresh_s=0.03, idle_s=0.2)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        sock = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=2)
        sock.sendall(b"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        sock.settimeout(0.18)
        data = b""
        end = time.time() + 0.28
        while time.time() < end:
            try:
                part = sock.recv(4096)
                if not part:
                    break
                data += part
            except socket.timeout:
                pass
        sock.close()
        assert data.count(b"event: snapshot") == 1, data
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)
