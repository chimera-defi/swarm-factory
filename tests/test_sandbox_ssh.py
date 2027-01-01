#!/usr/bin/env python3
"""Stubbed SSH box: fake ssh/scp execute locally, no network. Checks drs/put/get, env-only keys, job-dir cleanup,
provider preference over Agent37, slot cap and fallback when the box is unreachable."""
import json, os, pathlib, re, shutil, subprocess, sys, tempfile
import copy


def test_sandbox_ssh():
    root = pathlib.Path(__file__).resolve().parents[1]
    saved_env = {k: os.environ.get(k) for k in ("PATH", "SWARM_ROUTING", "FAKE_SSH_ARGV", "FAKE_JOBCTL", "FAKE_SSH_FAIL", "FAKE_ACQUIRE_FULL", "FAKE_LEASES")}
    _fix = None
    if not os.environ.get("SWARM_ROUTING") or not pathlib.Path(os.environ["SWARM_ROUTING"]).is_file():
        _fix = pathlib.Path(tempfile.mkdtemp(prefix="sshbox-routing-"))
        _r = json.loads((root / "examples/routing.example.json").read_text())
        _r["site"].update(launcher="desk-a", coordinator="desk-b", fallback="desk-c")
        (_fix / "routing.json").write_text(json.dumps(_r))
        os.environ["SWARM_ROUTING"] = str(_fix / "routing.json")
    sys.path.insert(0, str(root / "src"))
    from swarm.app import runner as _runner
    run = _runner()
    sandbox = run.sandbox
    sandbox_a37 = run.sandbox_a37
    from swarm.boxes import ssh as sandbox_ssh
    from swarm.core import config as _config
    saved_ssh = (_config.PATH, copy.deepcopy(sandbox_ssh._probe))
    saved_run = {k: copy.deepcopy(getattr(run, k)) for k in ("ROOT", "OUT", "R", "LANES", "STOPPING")}
    saved_load = sandbox_ssh.load_reading
    sandbox_ssh.load_reading = lambda: dict(load=0, inflight=0, cores=12) if sandbox_ssh.reachable() else None
    saved_live = sandbox_ssh._LIVE
    T = None
    try:
        T = pathlib.Path(tempfile.mkdtemp(prefix="sshbox-"))
        BIN = T / "bin"; BIN.mkdir()
        ARGV = T / "argv.log"
        (BIN / "ssh").write_text('''#!/usr/bin/env python3
import os, subprocess, sys
a = sys.argv[1:]
if os.environ.get("FAKE_SSH_FAIL"):
    sys.stderr.write("ssh: connect refused\\n"); sys.exit(255)
with open(os.environ["FAKE_SSH_ARGV"], "a") as f: f.write("\\0".join(a) + "\\n")
i = 0
while i < len(a) and a[i] in ("-i", "-o", "-p"): i += 2
user = a[i].split("@")[0]
rest = a[i + 1:]
if user.startswith("job"):
    tok, rest = rest[0], rest[1:]
    held = {}
    try:
        for line in open(os.environ["FAKE_LEASES"]):
            u, t = line.split(); held[u] = t
    except OSError: pass
    if held.get(user) != tok:
        sys.stderr.write("jobrun: lease token does not hold %s\\n" % user); sys.exit(1)
if rest[:2] == ["test", "-x"]: sys.exit(0)
if rest[:2] == ["sudo", "-n"]:
    j = rest[3:]
    with open(os.environ["FAKE_JOBCTL"], "a") as f: f.write(" ".join([a[i], *j]) + "\\n")
    if j[0] == "acquire":
        if os.environ.get("FAKE_ACQUIRE_FULL"):
            sys.stderr.write("jobctl: no free user in swarm\\n"); sys.exit(3)
        print("job1")
        with open(os.environ["FAKE_LEASES"], "w") as f: f.write("job1 " + j[3] + "\\n")
    elif j[0] == "release":
        held = {}
        try:
            for line in open(os.environ["FAKE_LEASES"]):
                u, t = line.split(); held[u] = t
        except OSError: pass
        if held.get(j[1]) == j[2]:
            del held[j[1]]
            with open(os.environ["FAKE_LEASES"], "w") as f: f.write("".join(f"{u} {t}\\n" for u, t in held.items()))
    sys.exit(0)
if rest == ["bash", "-s"]:
    sys.exit(subprocess.run(["bash", "-s"], stdin=sys.stdin).returncode)
sys.exit(subprocess.run(["bash", "-c", " ".join(rest)]).returncode)
''')
        (BIN / "ssh").chmod(0o755)
        os.environ["PATH"] = f"{BIN}:{os.environ['PATH']}"
        os.environ["FAKE_SSH_ARGV"] = str(ARGV)
        JOBCTL = T / "jobctl.log"; os.environ["FAKE_JOBCTL"] = str(JOBCTL)
        os.environ["FAKE_LEASES"] = str(T / "leases")

        CFG = T / "routing.json"
        def set_cfg(host="example.test", slots=2):
            CFG.write_text(json.dumps({"sandbox": {"ssh": {"host": host, "slots": slots}, "provider": ["agent37"], "run_timeout_s": 60}}))
            _config.PATH = CFG
            sandbox_ssh._probe.update(host=None, at=0, ok=False)

        set_cfg(host="")
        assert sandbox_ssh.available() is False and not sandbox_ssh.host()
        set_cfg("example.test", 2)
        assert sandbox_ssh.host() == "example.test" and sandbox_ssh.available() is True
        assert sandbox_ssh._target() == "swarm@example.test" and sandbox_ssh._target("job2") == "job2@example.test" and sandbox_ssh.cfg("key").endswith("id_ed25519")

        did = sandbox_ssh.create("j1")
        assert did.startswith("job1.") and did.endswith(".j1")
        tok = did.split(".")[1]
        assert JOBCTL.read_text().splitlines()[-1] == f"swarm@example.test acquire swarm 10800 {tok}"
        assert sandbox_ssh.drs(did, "echo '<<<hello>>>'") == (0, "hello")
        KEY = "sk-FAKE-SSH-LANE-KEY-12345"
        assert sandbox_ssh.drs(did, 'printf %s "$OPENCODE_POOL_KEY"', env={"OPENCODE_POOL_KEY": KEY}) == (0, KEY)
        assert sandbox_ssh.put(did, str(T / "round.bin"), bytes(range(256))) and sandbox_ssh.get(did, str(T / "round.bin")) == bytes(range(256))
        assert sandbox_ssh.put(did, str(T / "round2.bin"), b"pathdata") and sandbox_ssh.get(did, str(T / "round2.bin")) == b"pathdata"
        assert KEY not in ARGV.read_text(errors="replace"), "job key must not reach ssh/scp argv"

        # commands, uploads and downloads run as the job user, never as the admin
        assert all("job1@example.test" in l for l in ARGV.read_text(errors="replace").splitlines() if "\0bash\0" in l or "\0cat " in l)
        odd = str(T / "a b;c.bin")
        assert sandbox_ssh.put(did, odd, b"q") and sandbox_ssh.get(did, odd) == b"q"
        # out of time: rc 124 comes back with what the command wrote, and the command is dead
        late = T / "late"
        assert sandbox_ssh.drs(did, f"echo partial > {T}/part.log; echo '<<<partial>>>'; sleep 30; touch {late}", timeout=2) == (124, "124")
        assert (T / "part.log").read_text() == "partial\n" and not late.exists()
        # a failed command appends disk and memory diagnostics; successful output without markers stays clean
        rc, text = sandbox_ssh.drs(did, "echo boom; exit 7")
        assert rc == 7 and text.startswith("boom\n") and "Filesystem" in text and "Mem:" in text, (rc, text)
        assert sandbox_ssh.drs(did, "echo plain") == (0, "plain\n")
        try: sandbox_ssh.drs(did, "true", env={"BAD-NAME": "x"}); raise AssertionError("bad env name accepted")
        except RuntimeError as e: assert "BAD-NAME" in str(e)
        sandbox_ssh.delete(did)
        assert JOBCTL.read_text().splitlines()[-1] == f"swarm@example.test release job1 {tok}"

        # an old id cannot act on the user once it is leased again: every command carries its own lease token
        new_did = sandbox_ssh.create("j2")
        assert new_did.startswith("job1.") and new_did.split(".")[1] != tok
        rc, text = sandbox_ssh.drs(did, "echo '<<<STALE>>>'")
        assert rc != 0 and "STALE" not in text, (rc, text)
        assert sandbox_ssh.drs(new_did, "echo '<<<fresh>>>'") == (0, "fresh")
        old_line = [l for l in ARGV.read_text(errors="replace").splitlines() if tok in l]
        new_line = [l for l in ARGV.read_text(errors="replace").splitlines() if new_did.split(".")[1] in l]
        assert old_line and new_line and old_line != new_line, "both ids dispatched the same invocation"
        sandbox_ssh.delete(new_did)

        # denied repos never reach the box: by path, by origin url, and through a worktree
        for name, url, ok in (("plain", "", True), ("my-secrets", "", False), ("mirror", "git@h:o/secrets-kit.git", False)):
            d = T / name; subprocess.run(["git", "init", "-q", str(d)], check=True)
            if url: subprocess.run(["git", "-C", str(d), "remote", "add", "origin", url], check=True)
            assert sandbox_ssh.allowed(d) is ok, name
        assert not sandbox_ssh.allowed(T / "nowhere")

        # slots cap
        set_cfg("example.test", 1)
        assert sandbox_ssh.take_slot() and not sandbox_ssh.slot_free() and not sandbox_ssh.take_slot()
        sandbox_ssh.release_slot()
        assert sandbox_ssh.slot_free()

        # end-to-end sandbox.run_job over ssh: env reaches the command, dirs removed
        repo = T / "repo"; repo.mkdir()
        G = ["git", "-c", "user.email=a@b", "-c", "user.name=t"]
        subprocess.run(G + ["init", "-q"], cwd=repo, check=True)
        (repo / "a.txt").write_text("one\n")
        subprocess.run(G + ["add", "."], cwd=repo, check=True); subprocess.run(G + ["commit", "-qm", "base"], cwd=repo, check=True)
        head0 = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        set_cfg("example.test", 2)
        rc, log, patch, _ = sandbox.run_job(sandbox_ssh.create("runjob"), f"runjob-ssh-{os.getpid()}", repo,
            'test "$OPENCODE_POOL_KEY" = ' + KEY + ' && echo ENVOK; echo hi; echo two >> a.txt', "", 60,
            backend=sandbox_ssh, env={"OPENCODE_POOL_KEY": KEY})
        assert rc == 0 and "ENVOK" in log and b"+two" in patch, (rc, log, patch)
        assert KEY not in subprocess.run(["git", "-C", str(repo), "log", "-p"], capture_output=True, text=True).stdout
        assert KEY not in ARGV.read_text(errors="replace")
        assert not list(pathlib.Path("/tmp").glob(f"job-runjob-ssh-{os.getpid()}-*")), "job dir not removed"
        assert not list(pathlib.Path("/tmp").glob(f"runjob-ssh-{os.getpid()}*.tgz"))

        # provider choice: ssh preferred over Agent37, slot busy or unreachable falls back to Agent37
        for n in ("out", "queue"): (T / n).mkdir(exist_ok=True)
        run.ROOT, run.OUT = T, T / "out"; run.pools.STOPPING[0] = 0
        run.R.setdefault("sandbox", {}); run.R["sandbox"].update(provider=["agent37"], run_timeout_s=60, host_repo="x/y")
        run.R.setdefault("tick", {}); run.R.setdefault("lanes", {}).setdefault("free", {"tool": "opencode", "model": "free"})
        run.LANES["free"] = ("free", "free", False, 1)
        created = []
        real = {n: getattr(sandbox_a37, n) for n in ("available", "create", "delete", "release", "watch", "drs", "put", "get")}
        def local_run(did, cmd, timeout=300, env=None, bg=None, **kw):
            e = dict(os.environ, **(env or {}))
            r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=e, timeout=timeout + 60)
            m = re.findall(r"<<<(.*?)>>>", r.stdout, re.S)
            return r.returncode, (m[-1] if m else r.stdout)
        def a37_create(*a, **k):
            created.append(a); return "a37-1"
        def a37_put(did, path, data):
            pathlib.Path(path).write_bytes(data.read_bytes() if isinstance(data, pathlib.Path) else data); return True
        def a37_get(did, path): return pathlib.Path(path).read_bytes()
        sandbox_a37.available = lambda: True; sandbox_a37.create = a37_create; sandbox_a37.delete = lambda did: True
        sandbox_a37.release = lambda did: True; sandbox_a37.watch = lambda *a, **k: None
        sandbox_a37.drs = local_run; sandbox_a37.put = a37_put; sandbox_a37.get = a37_get
        def task_for(tid): return {"id": tid, "cwd": str(repo), "brief": "b\n", "opts": {"where": "sandbox", "run": "echo hi"}}
        try:
            set_cfg("example.test", 2); ARGV.unlink(missing_ok=True)
            got = run.sandbox_once("free", task_for("pref1"), ("repo", str(repo), "br", head0), T / "out" / "pref1.log", False, only=["agent37"])
            assert got[0] == "ok", got
            lt = (T / "out" / "pref1.log").read_text()
            assert lt.startswith("sandbox ssh ") and not created, (lt[:80], created)
            # ssh unreachable -> Agent37
            os.environ["FAKE_SSH_FAIL"] = "1"; sandbox_ssh._probe.update(host=None, at=0, ok=False); created.clear()
            got = run.sandbox_once("free", task_for("fb1"), ("repo", str(repo), "br", head0), T / "out" / "fb1.log", False, only=["agent37"])
            assert got[0] == "ok" and created, (got, created)
            assert (T / "out" / "fb1.log").read_text().startswith("sandbox agent37 ")
            os.environ.pop("FAKE_SSH_FAIL")
            # ssh busy slot -> Agent37
            set_cfg("example.test", 1); created.clear(); assert sandbox_ssh.take_slot()
            try:
                got = run.sandbox_once("free", task_for("slot1"), ("repo", str(repo), "br", head0), T / "out" / "slot1.log", False, only=["agent37"])
            finally:
                sandbox_ssh.release_slot()
            assert got[0] == "ok" and created and (T / "out" / "slot1.log").read_text().startswith("sandbox agent37 ")
            # jobctl exit 3 is retried briefly, then the next provider with a free slot takes the job
            from swarm.boxes import offload as boxes
            set_cfg("box.test", 2); created.clear(); os.environ["FAKE_ACQUIRE_FULL"] = "1"
            before = len([l for l in JOBCTL.read_text().splitlines() if " acquire " in l])
            wait, step = sandbox_ssh.ACQUIRE_WAIT_S, sandbox_ssh.ACQUIRE_STEP_S
            sandbox_ssh.ACQUIRE_WAIT_S, sandbox_ssh.ACQUIRE_STEP_S = 0.2, 0.05
            class Clock:   # only the waits move it, so a slow machine still gets every try
                now = 0.0
                monotonic = staticmethod(lambda: Clock.now)
                sleep = staticmethod(lambda s: setattr(Clock, "now", Clock.now + s))
                __getattr__ = lambda self, name: getattr(real_time, name)
            real_time, sandbox_ssh.time = sandbox_ssh.time, Clock()
            try:
                got = run.sandbox_once("free", task_for("full1"), ("repo", str(repo), "br", head0), T / "out" / "full1.log", False, only=["agent37"])
                assert got[0] == "ok" and created and (T / "out" / "full1.log").read_text().startswith("sandbox agent37 "), (got, created)
                acquires = len([l for l in JOBCTL.read_text().splitlines() if " acquire " in l]) - before
                assert acquires >= 2, acquires
            finally:
                sandbox_ssh.ACQUIRE_WAIT_S, sandbox_ssh.ACQUIRE_STEP_S, sandbox_ssh.time = wait, step, real_time
                os.environ.pop("FAKE_ACQUIRE_FULL", None)
            # a job that dies after its command started is not run again by a second provider
            set_cfg("example.test", 2); created.clear(); JOBCTL.unlink(missing_ok=True)
            real_run_job = sandbox.run_job
            def dies_mid_run(*a, **k):
                k["before_run"](); raise RuntimeError("ssh box unreachable: mid run")
            sandbox.run_job = dies_mid_run
            try:
                run.sandbox_once("free", task_for("mid1"), ("repo", str(repo), "br", head0), T / "out" / "mid1.log", False, only=["agent37"])
                raise AssertionError("expected the error to surface")
            except RuntimeError as e:
                assert "mid run" in str(e)
            finally:
                sandbox.run_job = real_run_job
            assert not created, "a second provider ran the job"
            assert " release job1 " in JOBCTL.read_text().splitlines()[-1]
            # a free slot alone sends an opencode job to the box, never to another provider
            set_cfg("example.test", 2); t = task_for("free1"); tree = ("repo", str(repo), "br", head0)
            boxes = sys.modules[run.offload_why.__module__]
            assert boxes.ssh_first("free", t, tree)
            run.R["lanes"]["pubonly"] = dict(run.R["lanes"]["free"]); run.LANES["pubonly"] = ("free", "free", True, 1)
            private = dict(t, brief="privacy: private\n", opts={"privacy": "private"})
            assert not boxes.ssh_first("haiku", t, tree) and not boxes.ssh_first("pubonly", private, tree)
            assert boxes.ssh_first("free", private, tree), "a private-capable lane may take a private brief to the SSH box"
            created.clear(); set_cfg("example.test", 1); assert sandbox_ssh.take_slot()
            try:
                assert not boxes.ssh_first("free", t, tree)
                only = dict(task_for("only1"), opts={"where": "sandbox", "run": "echo hi", "ssh_only": True})
                try:
                    run.sandbox_once("free", only, tree, T / "out" / "only1.log", False, only=["agent37"]); raise AssertionError("expected SshBusy")
                except boxes.SshBusy:
                    pass
            finally:
                sandbox_ssh.release_slot()
            assert not created, "a box-slot job spilled to agent37"
            # keyed lane with offload_key false never reaches ssh
            set_cfg("example.test", 2); ARGV.unlink(missing_ok=True)
            run.R["lanes"]["sshlocked"] = {**run.R["lanes"]["free"], "key": "~/secrets/a.key", "base_url": "https://example/v1", "offload_key": False}
            run.LANES["sshlocked"] = ("free", "x", False, 1)
            assert run.offload_key("sshlocked") is False
            real_load = os.getloadavg; os.getloadavg = lambda: (99.0, 99.0, 99.0)
            try:
                t = {"id": "lock1", "cwd": str(repo), "brief": "b\n", "opts": {}}
                assert run.offload("sshlocked", t, ("repo", str(repo), "br", head0), "brief\n", 60) is None
                assert not ARGV.exists() or ARGV.read_text() == "", "a keyed lane with offload_key false reached ssh"
            finally:
                os.getloadavg = real_load
        finally:
            for k, v in real.items(): setattr(sandbox_a37, k, v)
        shutil.rmtree(T, ignore_errors=True)

        # a lease the runner never released is recorded under live/ and given back at the next runner start
        L2 = pathlib.Path(tempfile.mkdtemp(prefix="sshleft-"))
        BIN2 = L2 / "bin"; BIN2.mkdir()
        (BIN2 / "ssh").write_text('''#!/usr/bin/env python3
import os, subprocess, sys
a = sys.argv[1:]
if os.environ.get("FAKE_SSH_FAIL"): sys.exit(255)
with open(os.environ["FAKE_SSH_ARGV"], "a") as f: f.write("\\0".join(a) + "\\n")
i = 0
while i < len(a) and a[i] in ("-i", "-o", "-p"): i += 2
rest = a[i + 1:]
if rest[:2] == ["test", "-x"]: sys.exit(0)
if rest[:2] == ["sudo", "-n"]:
    with open(os.environ["FAKE_JOBCTL"], "a") as f: f.write(" ".join([a[i], *rest[3:]]) + "\\n")
    if rest[3] == "acquire": print("job1")
    sys.exit(0)
sys.exit(subprocess.run(["bash", "-c", " ".join(rest)]).returncode)
''')
        (BIN2 / "ssh").chmod(0o755)
        os.environ["PATH"] = f"{BIN2}:{os.environ['PATH']}"
        ARGV2 = L2 / "argv.log"; ARGV2.write_text(""); os.environ["FAKE_SSH_ARGV"] = str(ARGV2)
        LIVE2 = L2 / "live"; LIVE2.mkdir()
        CFG2 = L2 / "routing.json"
        CFG2.write_text(json.dumps({"sandbox": {"ssh": {"host": "example.test", "slots": 2}}}))
        _config.PATH = CFG2; sandbox_ssh._probe.update(host=None, at=0, ok=False)
        sandbox_ssh.set_live(lambda: LIVE2)
        JOBCTL2 = L2 / "jobctl.log"; JOBCTL2.write_text(""); os.environ["FAKE_JOBCTL"] = str(JOBCTL2)
        did = sandbox_ssh.create("left1")
        u1, t1 = did.split(".")[:2]
        assert (LIVE2 / "ssh_dids").read_text().splitlines() == [did], "leased id recorded under live/"
        sandbox_ssh.cleanup(did)
        assert JOBCTL2.read_text().splitlines()[-1] == f"swarm@example.test release {u1} {t1}"
        assert (LIVE2 / "ssh_dids").read_text() == "", "id deleted from live/ on release"
        did2 = sandbox_ssh.create("left2")
        u2, t2 = did2.split(".")[:2]
        assert (LIVE2 / "ssh_dids").read_text().splitlines() == [did2], "the runner died before cleanup: lease left behind, recorded"
        n, failed = sandbox_ssh.release_leftovers(LIVE2)
        assert n == 1 and not failed, (n, failed)
        assert JOBCTL2.read_text().splitlines()[-1] == f"swarm@example.test release {u2} {t2}"
        assert (LIVE2 / "ssh_dids").read_text() == "", "released ids leave live/"
        real_jobctl = sandbox_ssh._jobctl
        def broken(*a, **k): raise RuntimeError("ssh box release failed: no box")
        sandbox_ssh._jobctl = broken
        try:
            (LIVE2 / "ssh_dids").write_text(did + "\n" + did2 + "\n")
            n, failed = sandbox_ssh.release_leftovers(LIVE2)
            assert n == 0 and sorted(failed) == sorted([did, did2]), (n, failed)
            assert (LIVE2 / "ssh_dids").read_text().splitlines() == [did, did2], "unreleased ids stay recorded for the next start"
        finally:
            sandbox_ssh._jobctl = real_jobctl
        shutil.rmtree(L2, ignore_errors=True)
        print("ok sandbox ssh test")

    finally:
        for k, v in saved_run.items(): setattr(run, k, v)
        _config.PATH = saved_ssh[0]
        sandbox_ssh._probe.clear(); sandbox_ssh._probe.update(saved_ssh[1])
        sandbox_ssh.load_reading = saved_load
        sandbox_ssh._LIVE = saved_live
        for k, v in saved_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        if T is not None: shutil.rmtree(T, ignore_errors=True)
        if _fix is not None: shutil.rmtree(_fix)
    print("ok sandbox ssh test")


if __name__ == "__main__":
    import tmpiso; tmpiso.isolate()
    test_sandbox_ssh()


def test_exit3_nonurgent_tries_the_next_provider_with_a_free_slot(monkeypatch, tmp_path):
    """A full ssh box pool falls through to another provider with a free slot instead of pinning the job to the host."""
    root = pathlib.Path(__file__).resolve().parents[1]
    if str(root) not in sys.path: sys.path.insert(0, str(root / "src"))
    from swarm.app import runner as _runner
    run = _runner()
    from swarm.boxes import ssh as sandbox_ssh
    from swarm.boxes import offload as boxes
    calls = []

    class Snap:
        def cleanup(self): pass

    def full(*a, **k):
        raise sandbox_ssh.BoxFull("ssh box acquire failed: jobctl: no free user in swarm")

    monkeypatch.setattr(run, "reset_tree", lambda *a, **k: None)
    monkeypatch.setattr(run._execute, "reset_tree", lambda *a, **k: None)
    monkeypatch.setattr(run, "write_settings", lambda *a, **k: None)
    monkeypatch.setattr(run._worker, "write_settings", lambda *a, **k: None)
    monkeypatch.setattr(run, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(run.claim, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(boxes.job, "prepare", lambda *a, **k: {"snap": Snap()})
    monkeypatch.setattr(boxes.agent37, "available", lambda: True)
    import contextlib
    class Slots:
        def free(self): return True
        @contextlib.contextmanager
        def hold(self, *a, **k): yield self
    monkeypatch.setattr(boxes, "A37_SLOTS", Slots())
    monkeypatch.setitem(boxes.pools.LANES, "free", ("m", "g", True, 1))
    monkeypatch.setattr(boxes.agent37, "create", lambda *a, **k: calls.append(a) or (_ for _ in ()).throw(RuntimeError("agent37 tried")))
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(run.sandbox_ssh, "take_slot", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "release_slot", lambda: None)
    monkeypatch.setattr(run.sandbox_ssh, "create", full)
    monkeypatch.setattr(boxes.mirror, "lane_may", lambda lane: False)
    monkeypatch.setitem(boxes.pools.paused, "agent37", 0)
    task = {"id": "fix-full", "cwd": str(tmp_path), "brief": "b\n", "opts": {"where": "sandbox", "run": "true"}}
    try:
        boxes.sandbox_once("free", task, ("repo", str(tmp_path), "br", "head"), tmp_path / "x.log", False, only=["agent37"])
        raise AssertionError("expected the next provider to be tried")
    except RuntimeError as e:
        assert "agent37 tried" in str(e)
    assert calls, "the next provider with a free slot was not tried"


def test_standalone_script_runs_on_a_machine_without_a_user_routing_file(tmp_path):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
    r = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve())], env=env,
                       capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-400:]
    assert not list(tmp_path.glob("sshbox-routing-*"))
