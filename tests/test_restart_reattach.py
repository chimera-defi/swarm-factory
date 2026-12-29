"""A runner restart keeps the box jobs that still run: the next runner takes them over instead of starting them again.

The box is this host: agent37's exec runs local bash, so the detached job really outlives the runner that started it."""
import json
import pathlib
import re
import subprocess
import threading
import time

import pytest

from conftest import git, healthy_host, lane, mkrepo, note_box_files, point_root
from fixtures_retry import put_brief, rows_for


def wait_for(check, secs=40):
    end = time.time() + secs
    while time.time() < end and not check(): time.sleep(0.1)
    return check()


class Rig:
    """One swarm root, one local "box" and a runner that can be stopped (its threads never act again) and started."""

    def __init__(self, stack, fake_bin, tmp, mp):
        self.tmp, self.mp, self.root = tmp, mp, stack.root
        self.run = stack.load("run"); point_root(self.root, self.run, stack.load("swarm.core.landing.proof")); fake_bin.add_runner_fakes("touch %s" % (tmp / "host-run"))
        self.a37 = a = self.run.sandbox_a37
        self.dead, self.deleted, self.released, self.created = set(), [], [], []
        self.ran, self.go = tmp / "ran", tmp / "go"
        self.committed, self.done = tmp / "committed", None
        self.launched, self.frozen = threading.Event(), threading.Event()
        healthy_host(mp, self.run)
        mp.setattr(a, "PIDF", str(tmp / "job.pid")); mp.setattr(a, "REAP", a.REAP.replace("/tmp/swarm-job.pid", str(tmp / "job.pid")))
        for k, v in dict(CACHE=str(tmp / "cache"), KEY_FILE=str(tmp / "oc-key"), HERE=self.root, _BOXES=self.root / ".a37_boxes.json", LAUNCH_WAIT=1, WAIT_S=1,
                         available=lambda: True, key=lambda: "k", balance=lambda: 1.0, manifest_boot=lambda w: "true", kinds=lambda c: [], watch=lambda *a, **k: None, _exec=self.exec,
                         create=self.create, delete=self.delete, release=self.release, put=self.put, get=lambda did, p: pathlib.Path(p).read_bytes(),
                         opencode_cmd=lambda *a, **k: self.job(),
                         _exec_response=lambda *a, **k: {"stdout": self.exec(*a, **k), "exit_code": 0}).items(): mp.setattr(a, k, v)
        for k, v in dict(offload_why=lambda *a, **k: "load", api_key=lambda *a, **k: "testkey", only_installed=lambda *a: None, job_slice=lambda: None, a37_sweeper=lambda: None,
                         serve=lambda: None, plan_used=lambda lane: 0).items(): mp.setattr(self.run, k, v)
        mp.setattr(self.run.deploy, "mark_running", lambda *a, **k: None)
        mp.setattr(self.run.signal, "signal", lambda *a: None); mp.setattr(self.run._execute, "stop_watch", lambda: None)
        self.repo = mkrepo(tmp / "repo")

    def job(self):
        return (f"echo x >> {self.ran}; echo two >> a.txt; git add -A; git commit -qm 'box commit'; touch {self.committed}; "
                f"while [ ! -e {self.go} ]; do sleep 0.1; done; echo three >> a.txt; "
                "echo the work is finished and committed on the branch")

    def exec(self, did, cmd, timeout, env=None):
        if threading.current_thread() in self.dead: self.frozen.set(); threading.Event().wait()
        note_box_files(cmd)
        out = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout).stdout
        if "setsid bash" in cmd: self.done = pathlib.Path(re.search(r"touch (\S+\.done)", cmd)[1]); self.launched.set()
        return out

    def put(self, did, path, data):
        pathlib.Path(path).write_bytes(data if isinstance(data, bytes) else pathlib.Path(data).read_bytes()); return True

    def create(self, *a, **k):
        did = f"box-{len(self.created) + 1}"; self.created.append(did)
        self.a37.LIVE.add(did); self.a37.BORN[did] = time.time(); self.a37.BTYPE[did] = "vm"; self.a37._save(); return did

    def delete(self, did): self.deleted.append(did); self.a37.LIVE.discard(did); return True

    def release(self, did): self.released.append(did)

    def start_job(self, name="work", extra=""):
        put_brief(self.root / "queue", name, self.repo, "Add two lines to a.txt and commit it.", extra)
        self.old = threading.Thread(target=self.run.worker, args=("free",), daemon=True); self.old.start()
        assert wait_for(self.ran.exists), rows_for(self.run, name)
        assert self.launched.wait(5), "the runner never finished its launch call"
        assert wait_for(self.committed.exists, secs=5), "the job never made its first commit"

    def stop(self):
        """SIGTERM: the stop runs to its os._exit, then nothing of the old process acts any more."""
        self.dead.add(self.old); self.mp.setattr(self.run._execute.os, "_exit", lambda c: None)
        self.run.on_term(None, None); self.run._execute.stop_all()
        if threading.current_thread() is not self.old:   # still awake at teardown, it would run on into the next tests
            assert wait_for(lambda: self.frozen.is_set() or not self.old.is_alive(), secs=15), "the stopped runner still acts"

    def start(self):
        """A new process: empty memory, the same disk."""
        r, a = self.run, self.a37
        for x in (a.LIVE, a.BORN, a.BTYPE, a.USES, a.SECRET, a.REPOS, a.TAINT, r.BOXED, r.running): x.clear()
        a.POOL.clear(); r.pools.active.update(dict.fromkeys(r.pools.active, 0)); r.pools.STOPPING[0] = False
        r.A37_SLOTS.held = 0
        r.main()

    def rows(self, state, name="work"): return [c for c in rows_for(self.run, name) if c[3] == state]


@pytest.fixture
def rig(swarm_stack, fake_bin, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1})
    r = Rig(st, fake_bin, tmp_path, monkeypatch)
    yield r
    (r.root / "STOP").touch(); r.go.touch(); r.run.pools.STOPPING[0] = False
    for t in threading.enumerate():
        if t is not threading.current_thread() and not t.daemon and t.is_alive(): t.join(15)


def test_a_restart_takes_over_the_box_job_that_still_runs(rig):
    rig.start_job(); rig.stop()
    assert not rig.rows("stopped"), rig.rows("stopped")
    rig.start()
    assert not (rig.root / "queue" / "work.md").exists(), "the brief of a running box job is not queued again"
    assert not rig.a37.POOL and rig.run.pools.active["free"] == 1 and rig.run.A37_SLOTS.held == 1, "its box, lane slot and box slot stay taken"
    rig.go.touch()
    assert wait_for(lambda: rig.rows("ok")), rows_for(rig.run, "work")
    assert wait_for((rig.root / "done" / "work.md").exists)
    assert rig.ran.read_text() == "x\n" and rig.created == ["box-1"], "the job ran once, on one box"
    assert git(rig.repo, "show", "lane/work-swarm:a.txt") == "base\ntwo\nthree\n"
    assert wait_for(lambda: rig.run.pools.active["free"] == 0) and rig.run.A37_SLOTS.held == 0 and not rig.run.running
    assert rig.released == ["box-1"] and not rig.deleted and not list((rig.root / "live").glob("*.box.json"))


def test_a_restart_during_box_setup_keeps_the_box_and_still_runs_the_job(rig, monkeypatch):
    """12-29: deploys cut box jobs during their first minutes. The box exists and bills setup time before run state exists,
    so the record cannot wait for the detached job launch: the next runner reuses that box and runs the job once."""
    setup_started = threading.Event(); setup_go = rig.tmp / "setup-go"; seen = []
    real_exec = rig.exec
    def slow_setup(did, cmd, timeout, env=None):
        seen.append(cmd[:160])
        if not setup_started.is_set() and "setsid bash" in cmd:
            setup_started.set()   # the boot runs detached (its timeout is past the direct-call cap): this is its launch call
            cmd = f"while [ ! -e {setup_go} ]; do sleep 0.1; done; " + cmd
        out = real_exec(did, cmd, timeout, env=env)
        if threading.current_thread() in rig.dead: rig.frozen.set(); threading.Event().wait(300)
        return out
    monkeypatch.setattr(rig.a37, "_exec", slow_setup)   # the boot's detached launch calls the module function directly, not Rig.exec
    put_brief(rig.root / "queue", "work", rig.repo, "Add two lines to a.txt and commit it.", "")
    rig.old = threading.Thread(target=rig.run.worker, args=("free",), daemon=True); rig.old.start()
    assert wait_for(setup_started.is_set, secs=30), (rows_for(rig.run, "work"), seen, rig.created)
    assert not rig.ran.exists(), "the model command has not started: this restart lands during box setup"
    threading.Thread(target=lambda: (time.sleep(0.2), setup_go.touch()), daemon=True).start()
    rig.stop()
    assert (rig.root / "live" / "work.box.json").exists(), "a box that is still being set up must already be adoptable"
    rig.start()
    assert not (rig.root / "queue" / "work.md").exists(), "the brief of a box job in setup is not queued again"
    rig.go.touch()
    assert wait_for(lambda: rig.rows("ok")), rows_for(rig.run, "work")
    assert rig.created == ["box-1"], "the restarted runner reused the box it adopted; it did not buy a second one"
    assert rig.ran.read_text() == "x\n" and git(rig.repo, "show", "lane/work-swarm:a.txt") == "base\ntwo\nthree\n"


def test_a_job_that_ended_while_the_runner_was_down_is_collected(rig):
    rig.start_job(); rig.stop(); rig.go.touch()
    assert wait_for(rig.done.exists, secs=5), "the detached job never finished"
    rig.start()
    assert wait_for(lambda: rig.rows("ok")), rows_for(rig.run, "work")
    assert rig.ran.read_text() == "x\n" and git(rig.repo, "show", "lane/work-swarm:a.txt") == "base\ntwo\nthree\n"


def test_work_of_a_job_the_box_lost_is_collected_before_it_is_queued_again(rig):
    rig.start_job(); rig.stop()
    rig.mp.setitem(rig.run.pools.LANES, "other", rig.run.pools.LANES["free"])   # with one lane, one failure means every lane failed and no continuation stays
    subprocess.run(["pkill", "-9", "-s", (rig.tmp / "job.pid").read_text().strip()], check=True)
    rig.start()
    assert wait_for((rig.root / "done" / "work.md").exists), rows_for(rig.run, "work")
    assert wait_for((rig.root / "queue" / "work-cont.md").exists), rows_for(rig.run, "work")   # queued just after the brief moves to done/
    assert git(rig.repo, "show", "lane/work-swarm:a.txt") == "base\ntwo\n"


def test_a_box_that_is_gone_puts_the_brief_back_in_the_queue(rig):
    rig.start_job(); rig.stop()
    def gone(*a, **k): raise RuntimeError("agent37 HTTP 404")
    rig.mp.setattr(rig.a37, "_exec", gone); rig.mp.setattr(rig.run._offload, "PROBE_WAIT_S", 0)
    rig.start()
    assert wait_for((rig.root / "queue" / "work.md").exists), rows_for(rig.run, "work")
    assert [c[4] for c in rig.rows("stopped")] == ["requeued"] and wait_for(lambda: rig.run.A37_SLOTS.held == 0) and rig.run.pools.active["free"] == 0
    assert not list((rig.root / "live").glob("*.box.json"))


def test_a_job_cancelled_while_the_runner_was_down_ends_and_its_box_goes(rig):
    rig.start_job(); rig.stop()
    (rig.root / "live" / "work.cancel").write_text("wrong brief\n")
    rig.start()
    assert (rig.root / "done" / "work.md").exists() and [c[4] for c in rig.rows("stopped")] == ["cancelled: wrong brief"]
    assert rig.deleted == ["box-1"] and not list((rig.root / "live").glob("*.box.json"))


def test_the_record_holds_no_key_and_a_keyed_box_survives_the_restart(rig):
    rig.start_job()
    rec = (rig.root / "live" / "work.box.json").read_text()
    assert "testkey" not in rec and json.loads(rec)["did"] == "box-1"
    a = rig.a37; a.SECRET.add("box-1"); a._save(); rig.stop()
    a.LIVE.clear(); a.SECRET.clear(); a._load({"box-1"})
    assert "box-1" in a.LIVE and "box-1" in a.SECRET and not a.POOL and not rig.deleted
    a._load()
    assert rig.deleted == ["box-1"], "a keyed box no job runs on is still deleted"


def test_a_short_box_job_also_survives_a_restart(swarm_stack, fake_bin, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane(time_limit_s=60)}, agent37={"pool_max": 1})
    r = Rig(st, fake_bin, tmp_path, monkeypatch)
    try:
        r.start_job(); r.stop()
        r.start()
        assert not (r.root / "queue" / "work.md").exists()
        assert r.created == ["box-1"]
        r.go.touch()
        assert wait_for(lambda: r.rows("ok")), rows_for(r.run, "work")
        assert git(r.repo, "show", "lane/work-swarm:a.txt") == "base\ntwo\nthree\n" and r.ran.read_text() == "x\n"
    finally:
        (r.root / "STOP").touch(); r.go.touch(); r.run.pools.STOPPING[0] = False


def test_a_restart_between_box_release_and_patch_apply_keeps_the_result(swarm_stack, fake_bin, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1})
    r = Rig(st, fake_bin, tmp_path, monkeypatch)
    stopped = threading.Event()
    real = r.run._offload.job.park_refs
    def park_then_crash(*a, **k):
        if not stopped.is_set():
            stopped.set(); r.stop(); threading.Event().wait()
        return real(*a, **k)
    monkeypatch.setattr(r.run._offload.job, "park_refs", park_then_crash)
    try:
        r.start_job(); r.go.touch()
        assert stopped.wait(30), "the job never reached patch apply"
        r.start()
        assert wait_for(lambda: r.rows("ok")), rows_for(r.run, "work")
        assert r.created == ["box-1"] and r.ran.read_text() == "x\n"
        assert git(r.repo, "show", "lane/work-swarm:a.txt") == "base\ntwo\nthree\n"
    finally:
        (r.root / "STOP").touch(); r.go.touch(); r.run.pools.STOPPING[0] = False


def test_a_save_that_waited_for_the_lock_writes_the_present_boxes(rig):
    a = rig.a37; a.LIVE.add("box-9")
    with a._slock:
        t = threading.Thread(target=a._save); t.start()
        wait_for(lambda: False, secs=0.3)
        a.SECRET.add("box-9")
    t.join(5)
    assert json.loads(a._BOXES.read_text())["box-9"][2] == 1, "the keyed flag set meanwhile is kept"
