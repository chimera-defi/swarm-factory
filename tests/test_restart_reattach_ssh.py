"""A runner restart keeps an SSH box job that still runs: the recorded lease is kept, and the next runner takes the detached job over like an Agent37 one."""
import pathlib
import re
import subprocess
import sys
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
    """One swarm root, one fake SSH box whose detached jobs really outlive the runner."""

    def __init__(self, stack, fake_bin, tmp, mp):
        self.tmp, self.mp, self.root = tmp, mp, stack.root
        self.run = stack.load("run"); point_root(self.root, self.run, stack.load("swarm.core.landing.proof")); fake_bin.add_runner_fakes("touch %s" % (tmp / "host-run"))
        self.ssh = s = self.run.sandbox_ssh
        self.box = tmp / "box"; self.box.mkdir(exist_ok=True)
        self.dead, self.dids, self.released = set(), [], []
        self.ran, self.go = tmp / "ran", tmp / "go"
        self.committed = tmp / "committed"
        self.launched, self.frozen = threading.Event(), threading.Event()
        healthy_host(mp, self.run)
        for k, v in dict(host=lambda: "box.test", reachable=lambda: True, available=lambda: True, allowed=lambda tree: True, denied=lambda p: False,
                         slot_free=lambda: True, take_slot=lambda: True, release_slot=lambda: None, signed_in=lambda t: True,
                         release_leftovers=lambda *a, **k: (0, []), BOOTS=[], kinds=lambda c: [], manifest_boot=lambda w: "true",
                         create=self.create, cleanup=self.cleanup, delete=self.delete, put=self.put, get=lambda did, p: pathlib.Path(p).read_bytes(),
                         drs=self.drs, bg_wait=self.bg_wait, bg_state=self.bg_state).items():
            mp.setattr(s, k, v, raising=False)
        mp.setattr(self.run.sandbox_a37, "opencode_cmd", lambda *a, **k: self.job())
        for k, v in dict(offload_why=lambda *a, **k: "load", api_key=lambda *a, **k: "testkey", only_installed=lambda *a: None, job_slice=lambda: None, a37_sweeper=lambda: None,
                         serve=lambda: None, plan_used=lambda lane: 0).items(): mp.setattr(self.run, k, v)
        mp.setattr(self.run.deploy, "mark_running", lambda *a, **k: None)
        mp.setattr(self.run.signal, "signal", lambda *a: None); mp.setattr(self.run._execute, "stop_watch", lambda: None)
        self.repo = mkrepo(tmp / "repo")

    def _frozen(self):
        if threading.current_thread() in self.dead: self.frozen.set(); threading.Event().wait(300)

    def job(self):
        return (f"echo x >> {self.ran}; echo two >> a.txt; git add -A; git commit -qm 'box commit'; touch {self.committed}; "
                f"while [ ! -e {self.go} ]; do sleep 0.1; done; echo three >> a.txt; "
                "echo the work is finished and committed on the branch")

    def create(self, *a, **k):
        did = f"job{len(self.dids) + 1}.deadbeef.{a[0] if a else 'job'}"; self.dids.append(did); return did

    def cleanup(self, did): self.released.append(did)

    def delete(self, did): self.cleanup(did); return True

    def put(self, did, path, data):
        p = pathlib.Path(path); p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data if isinstance(data, bytes) else pathlib.Path(data).read_bytes()); return True

    def drs(self, did, cmd, timeout=300, env=None, bg=None):
        self._frozen()
        if bg:
            n = bg
            (self.box / pathlib.Path(n).name).parent.mkdir(parents=True, exist_ok=True)
            stem = self.box / re.sub(r"[^A-Za-z0-9_.-]", "_", pathlib.Path(n).name)
            (self.box / f"{stem.name}.sh").write_text(cmd)
            subprocess.Popen(["bash", "-c", f"bash {stem}.sh > {stem}.out 2>&1; c=$?; echo $c > {stem}.code; touch {stem}.done"],
                             cwd=self.box, start_new_session=True)
            self.launched.set()
            return self.bg_wait(did, stem, time.time() + timeout)
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout + 60)
        out = r.stdout
        m = re.findall(r"<<<(.*?)>>>", out, re.S)
        return r.returncode, (m[-1] if m else out)

    def bg_wait(self, did, n, end):
        while time.time() < end:
            self._frozen()
            if (self.box / f"{pathlib.Path(n).name}.done").exists():
                out = (self.box / f"{pathlib.Path(n).name}.out").read_text(errors="replace")
                m = re.findall(r"<<<(.*?)>>>", out, re.S)
                code = (self.box / f"{pathlib.Path(n).name}.code")
                rc = int(code.read_text().strip() or 0) if code.exists() else 0
                return rc, (m[-1] if m else out)
            time.sleep(0.1)
        out = (self.box / f"{pathlib.Path(n).name}.out").read_text(errors="replace") if (self.box / f"{pathlib.Path(n).name}.out").exists() else ""
        m = re.findall(r"<<<(.*?)>>>", out, re.S)
        return 124, (m[-1] if m else out + "\n<<<124>>>")

    def bg_state(self, did, n):
        stem = self.box / f"{pathlib.Path(n).name}"
        if (self.box / f"{stem.name}.done").exists(): return "done"
        if not (self.box / f"{stem.name}.sh").exists(): return "none"
        return "running"

    def start_job(self, name="work", extra=""):
        put_brief(self.root / "queue", name, self.repo, "Add two lines to a.txt and commit it.", extra)
        self.old = threading.Thread(target=self.run.worker, args=("free",), daemon=True); self.old.start()
        assert wait_for(self.ran.exists), rows_for(self.run, name)
        assert self.launched.wait(5), "the runner never finished its launch call"
        assert wait_for(self.committed.exists, secs=5), "the job never made its first commit"

    def stop(self):
        self.dead.add(self.old); self.mp.setattr(self.run._execute.os, "_exit", lambda c: None)
        self.run.on_term(None, None); self.run._execute.stop_all()
        if threading.current_thread() is not self.old:
            assert wait_for(lambda: self.frozen.is_set() or not self.old.is_alive(), secs=15), "the stopped runner still acts"

    def start(self):
        r = self.run
        for x in (r.BOXED, r.running): x.clear()
        r.pools.active.update(dict.fromkeys(r.pools.active, 0)); r.pools.STOPPING[0] = False
        r.main()

    def rows(self, state, name="work"): return [c for c in rows_for(self.run, name) if c[3] == state]


@pytest.fixture
def rig(swarm_stack, fake_bin, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, sandbox={"provider": ["ssh"], "ssh": {"host": "box.test", "slots": 2}})
    r = Rig(st, fake_bin, tmp_path, monkeypatch)
    yield r
    (r.root / "STOP").touch(); r.go.touch(); r.run.pools.STOPPING[0] = False
    for t in threading.enumerate():
        if t is not threading.current_thread() and not t.daemon and t.is_alive(): t.join(15)


def test_a_restart_takes_over_the_ssh_box_job_that_still_runs(rig):
    rig.start_job(); rig.stop()
    assert not rig.rows("stopped"), rig.rows("stopped")
    assert (rig.root / "live" / "work.box.json").exists(), "the ssh job is recorded like an Agent37 one"
    rec = __import__("json").loads((rig.root / "live" / "work.box.json").read_text())
    assert rec.get("prov") == "ssh" and "testkey" not in (rig.root / "live" / "work.box.json").read_text()
    assert not rig.released, "the lease of the job that still runs is not given back"
    def broken(*a, **k): raise FileNotFoundError("ssh_dids.tmp")
    rig.mp.setattr(rig.ssh, "release_leftovers", broken)   # 27 Dec: this stopped the runner seven seconds after a restart
    rig.start()
    assert not (rig.root / "queue" / "work.md").exists(), "the brief of a running box job is not queued again"
    assert rig.run.pools.active["free"] == 1 and not rig.run.A37_SLOTS.held
    rig.go.touch()
    assert wait_for(lambda: rig.rows("ok")), rows_for(rig.run, "work")
    assert wait_for((rig.root / "done" / "work.md").exists)
    assert rig.ran.read_text() == "x\n" and len(rig.dids) == 1, "the job ran once, on one lease"
    assert git(rig.repo, "show", "lane/work-swarm:a.txt") == "base\ntwo\nthree\n"
    assert wait_for(lambda: rig.run.pools.active["free"] == 0) and not rig.run.running
    assert rig.released and not list((rig.root / "live").glob("*.box.json"))


def test_a_box_that_does_not_answer_at_the_restart_keeps_its_job(rig):
    rig.start_job(); rig.stop(); looks = []
    def stalled(did, n):
        looks.append(1)
        if len(looks) < 6: raise RuntimeError("ssh box unreachable: TimeoutExpired")
        return rig.bg_state(did, n)
    rig.mp.setattr(rig.ssh, "bg_state", stalled); rig.mp.setattr(rig.run._offload, "PROBE_WAIT_S", 0)
    rig.start(); rig.go.touch()
    assert wait_for(lambda: rig.rows("ok")), rows_for(rig.run, "work")
    assert rig.ran.read_text() == "x\n" and not rig.rows("stopped"), "the job ran once"


def test_a_job_cancelled_while_its_box_does_not_answer_is_not_queued_again(rig):
    rig.start_job(); rig.stop()
    def silent(*a, **k): raise RuntimeError("ssh box unreachable: TimeoutExpired")
    rig.mp.setattr(rig.ssh, "bg_state", silent); rig.mp.setattr(rig.ssh, "bg_wait", silent); rig.mp.setattr(rig.run._offload, "PROBE_WAIT_S", 0)
    (rig.root / "live" / "work.cancel").write_text("wrong brief\n")
    rig.start()
    assert wait_for((rig.root / "done" / "work.md").exists), rows_for(rig.run, "work")
    assert not (rig.root / "queue" / "work.md").exists() and [c[4] for c in rig.rows("stopped")] == ["cancelled: wrong brief"]


def test_a_finished_ssh_box_job_leaves_no_record_for_the_next_start(rig):
    rig.start_job(); rig.go.touch()
    assert wait_for(lambda: rig.rows("ok")), rows_for(rig.run, "work")
    assert not list((rig.root / "live").glob("*.box.json"))
    rig.run.pools.STOPPING[0] = True; rig.old.join(15)


def test_two_processes_share_the_file_of_leased_ids(tmp_path, monkeypatch):
    """The runner and another swarm process write live/ssh_dids at once: no id is lost and neither fails."""
    from swarm.boxes import ssh
    code = ("import pathlib, sys; from swarm.boxes import ssh; ssh.set_live(lambda: pathlib.Path(sys.argv[1]))\n"
            "for i in range(150): ssh._record(f'job{i}.{sys.argv[2]}.x'); i % 2 and ssh._unrecord(f'job{i}.{sys.argv[2]}.x')")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), n]) for n in "ab"]
    assert [p.wait(60) for p in procs] == [0, 0]
    left = (tmp_path / "ssh_dids").read_text().split()
    assert sorted(left) == sorted(f"job{i}.{n}.x" for n in "ab" for i in range(0, 150, 2))
    monkeypatch.setattr(ssh, "host", lambda: "box.test"); monkeypatch.setattr(ssh, "reachable", lambda: True)
    monkeypatch.setattr(ssh, "_LIVE", lambda: tmp_path)
    monkeypatch.setattr(ssh, "_jobctl", lambda *a: ssh._record("job7.cc.new"))
    assert ssh.release_leftovers(tmp_path, keep={left[0]}) == (len(left) - 1, [])
    assert (tmp_path / "ssh_dids").read_text().split() == [left[0], "job7.cc.new"], "a lease taken during the cleanup stays on file"


def test_a_restart_takes_over_the_ssh_box_group_that_still_runs(rig):
    """A grouped box run keeps one record; after a restart the runner attaches its running member and finishes the group on the same box."""
    put_brief(rig.root / "queue", "work", rig.repo, "Add two lines to a.txt and commit it.", "", age=120)
    put_brief(rig.root / "queue", "work2", rig.repo, "Add one more line to the file and commit it.", "", age=110)
    rig.old = threading.Thread(target=rig.run.worker, args=("free",), daemon=True); rig.old.start()
    assert wait_for(rig.ran.exists), rows_for(rig.run, "work")
    assert rig.launched.wait(5), "the runner never finished its launch call"
    assert wait_for(lambda: any((rig.root / "live").glob("*.box.json")), secs=5), "the group has a box record"
    assert wait_for(rig.committed.exists, secs=5), "the first group member never made its commit"
    rec = __import__("json").loads(next((rig.root / "live").glob("*.box.json")).read_text())
    assert rec.get("group") and len(rec["group"].get("order", [])) == 2 and rec["group"].get("current") in ("work", "work2"), rec
    rig.stop()
    assert not rig.rows("stopped"), "the grouped run is left for the next runner"
    assert not rig.released, "the lease of the running group is kept"
    rig.start()
    assert not (rig.root / "queue" / "work.md").exists() and not (rig.root / "queue" / "work2.md").exists()
    rig.go.touch()
    assert wait_for(lambda: rig.rows("ok", "work") and rig.rows("ok", "work2")), rows_for(rig.run, "work")
    assert wait_for(lambda: (rig.root / "done" / "work.md").exists() and (rig.root / "done" / "work2.md").exists())
    assert len(rig.dids) == 1, "the group ran once on one lease"
    assert rig.ran.read_text().count("x\n") == 2, rig.ran.read_text()
    assert not list((rig.root / "live").glob("*.box.json"))
