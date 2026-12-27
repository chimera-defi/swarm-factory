"""A runner restart keeps an SSH box job that still runs: the recorded lease is kept, and the next runner takes the detached job over like an Agent37 one."""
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
                         drs=self.drs, bg_wait=self.bg_wait, bg_state=self.bg_state, _pidf=lambda did: str(self.box / "job.pid")).items():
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
    r.go.touch(); r.run.pools.STOPPING[0] = False
    for t in threading.enumerate():
        if t is not threading.current_thread() and not t.daemon and t.is_alive(): t.join(15)


def test_a_restart_takes_over_the_ssh_box_job_that_still_runs(rig):
    rig.start_job(); rig.stop()
    assert not rig.rows("stopped"), rig.rows("stopped")
    assert (rig.root / "live" / "work.box.json").exists(), "the ssh job is recorded like an Agent37 one"
    rec = __import__("json").loads((rig.root / "live" / "work.box.json").read_text())
    assert rec.get("prov") == "ssh" and "testkey" not in (rig.root / "live" / "work.box.json").read_text()
    assert not rig.released, "the lease of the job that still runs is not given back"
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
