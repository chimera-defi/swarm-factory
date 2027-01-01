"""End-to-end safety net for the swarm rewrite, run against today's code.

Hermetic: temporary dirs and routing config only, fake executables first on PATH, no network, no
live state, no real crss/bus/notify/systemctl calls.
"""
import contextlib
import importlib
import io
import json
import os
import pathlib
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from conftest import age_tree, commit, git, healthy_host, lane, mkrepo, point_root
from swarm.app import runner

run = runner()


def _put(queue, name, cwd, body, extra="", age=60):
    f = pathlib.Path(queue) / f"{name}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{extra}{body}\n")
    os.utime(f, (time.time() - age,) * 2)
    return f


def _clear_taken(run, root):
    run.running.clear()
    for p in (pathlib.Path(root) / "taken").glob("*.md"):
        p.unlink()


def test_paid_lane_over_spend_stop_starts_nothing_and_resumes_when_lifted(swarm_stack, tmp_path,
                                                                            fake_bin, monkeypatch):
    stack = swarm_stack({
        "paid": lane(tool="opencode", model="test/paid", gateway="zen", cap=1, privacy="any",
                     billing="payg", daily_usd=5),
    })
    root = stack.root
    from swarm import ops_loop as o
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, o, run)
    healthy_host(monkeypatch, run)
    monkeypatch.setattr(run, "api_key", lambda path="~/secrets/a.key": "testkey")
    monkeypatch.setattr(run.pools, "api_key", lambda path="~/secrets/a.key": "testkey")
    fake_bin.add_runner_fakes('echo ok')

    repo = mkrepo(tmp_path / "repo")
    day = time.strftime("%Y-%m-%d", time.gmtime())
    con = sqlite3.connect(root / "telemetry.db")
    con.execute("CREATE TABLE jobs (id TEXT, lane TEXT, ended TEXT, cost_usd REAL, cost_source TEXT)")
    con.execute("INSERT INTO jobs VALUES ('j1', 'paid', ?, 6.0, 'reported')", (day + "T01:00Z",))
    con.commit()
    con.close()

    assert "paid" in o.paid_stops(o.sw.load()["lanes"], {"paid": 6.0}, {"daily_usd": 10}, root)
    _put(root / "queue", "work", repo, "Do the paid work.")
    assert o.paid_guard({}).startswith("STOPPED")
    assert run.paid_halted("paid") is True

    class Clock:
        def __getattr__(self, name):
            return getattr(time, name)
        def sleep(self, seconds):
            (root / "STOP").write_text("")
    with monkeypatch.context() as m:
        clock = Clock()
        for mod in (run, *run._OWNERS, run._jobproc, run._brief):
            if hasattr(mod, "time"): m.setattr(mod, "time", clock)
        run.worker("paid")
    (root / "STOP").unlink()
    assert "opencode" not in fake_bin.calls(), "paid lane over its spend stop must start nothing"
    assert (root / "queue" / "work.md").exists()

    conf = json.loads(stack.routing.read_text())
    conf["lanes"]["paid"]["daily_usd"] = 10
    stack.routing.write_text(json.dumps(conf))
    assert o.paid_guard({}) == "" and not (root / "PAID_STOP.json").exists()
    assert run.paid_halted("paid") is False
    task = run.take("paid")
    assert task and task["id"] == "work", "stop lifted: the paid lane starts queued work again"
    state, got, log = run.run("paid", task)
    assert "opencode" in fake_bin.calls(), "paid lane did not run after the stop was lifted"


def test_private_brief_never_taken_by_public_only_lane_and_taken_by_private_capable(swarm_stack, tmp_path):
    stack = swarm_stack({
        "pub": lane(tool="opencode", model="test/pub", gateway="test", cap=1, privacy="public"),
        "any": lane(tool="opencode", model="test/any", gateway="test", cap=1, privacy="any"),
    }, repos={"safe": [str(tmp_path / "pubrepo")]})
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, run)
    pubrepo = mkrepo(tmp_path / "pubrepo")
    privrepo = mkrepo(tmp_path / "private-repo")

    cases = [
        ("header", pubrepo, "", "privacy: private\nDo private work."),
        ("marker", pubrepo, "", "Read priv_reports/note.md and do the work."),
        ("private-repo", privrepo, "", "Do the work in this private repo."),
    ]
    for name, repo, extra, body in cases:
        f = _put(root / "queue", name, repo, body, extra=extra)
        assert run.take("pub") is None, f"public-only lane took {name} brief"
        assert f.exists(), f"{name} brief must stay queued for a private-capable lane"
        task = run.take("any")
        assert task and task["id"] == name, f"private-capable lane did not take {name} brief"
        _clear_taken(run, root)


def test_private_wins_over_safe_even_when_the_brief_text_omits_the_repo_name(swarm_stack, tmp_path):
    """A repo listed in both repos.safe and repos.private is never public: a brief whose cwd is a worktree of it
    (so its text does not carry the repo name) must still stay off a public-only lane."""
    ws = tmp_path / "workspace"
    stack = swarm_stack({
        "pub": lane(tool="opencode", model="test/pub", gateway="test", cap=1, privacy="public"),
        "any": lane(tool="opencode", model="test/any", gateway="test", cap=1, privacy="any"),
    }, repos={"workspace": str(ws), "safe": ["privrepo"], "private": ["privrepo"]})
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, run)
    privrepo = mkrepo(ws / "privrepo")
    wt = root / "work" / "wt"
    git(privrepo, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
    f = _put(root / "queue", "worktree-cwd", wt, "Do the work.")
    assert run.take("pub") is None, "public-only lane took a brief in a worktree of a repo listed private"
    assert f.exists(), "the brief must stay queued for a private-capable lane"
    task = run.take("any")
    assert task and task["id"] == "worktree-cwd"


def test_planted_fake_key_never_reaches_out_status_telemetry_or_printed_output(swarm_stack, tmp_path,
                                                                                fake_bin, monkeypatch):
    stack = swarm_stack({"plain": lane(tool="opencode", model="test/plain", gateway="test", cap=1,
                                       privacy="any")})
    root = stack.root
    import datetime as dt
    from swarm.app import runner as _runner
    run = _runner()
    from swarm.core import telemetry as tm
    point_root(root, run, tm)
    healthy_host(monkeypatch, run)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tm.OCDB = str(tmp_path / "missing-opencode.db")

    brief_key = f"sk-live-{'briefleak'}1234567890"   # built here: no token shape in the source
    out_key = "sk-live-outputleak123456789"
    env_key = f"sk-live-{'envleak'}12345678901"
    config_key = "sk-live-configkey1234567890"
    monkeypatch.setenv("SWARM_TEST_KEY", env_key)
    monkeypatch.setattr(run, "api_key", lambda path="~/secrets/a.key": config_key)
    monkeypatch.setattr(run.pools, "api_key", lambda path="~/secrets/a.key": config_key)
    fake_bin.add_runner_fakes(
        f'printf "ARGV:%s\\n" "$*"\n'
        f'printf "ENV:%s\\n" "$SWARM_TEST_KEY"\n'
        f'printf "OUT:%s\\n" {out_key!r}\n'
        f'exit 1\n'
    )
    repo = mkrepo(tmp_path / "repo")

    printed = io.StringIO()
    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
        # key written into a queued brief file is parked at take(), with the value withheld
        _put(root / "queue", "briefleak", repo, f"Do the work with {brief_key}")
        assert run.take("plain") is None
        # key in the task brief is redacted before the lane prompt; lane output and env echo keys
        task = {"id": "leakrun", "cwd": str(repo), "brief": f"Do the task.\n{brief_key}\n", "opts": {}}
        state, got, log = run.run("plain", task)
        run.note("plain", task["id"], state, got, log)

    con = tm.connect()
    con.close()
    tm.ingest(now=dt.datetime.now(dt.timezone.utc))
    tm.ingest_failures(now=dt.datetime.now(dt.timezone.utc))

    keys = (brief_key, out_key, env_key)
    leaks = []
    for p in (root / "out").rglob("*"):
        if p.is_file():
            text = p.read_text(errors="replace")
            for k in keys:
                if k in text:
                    leaks.append((str(p.relative_to(root)), k))
    status = (root / "STATUS.tsv").read_text(errors="replace")
    for k in keys:
        if k in status:
            leaks.append(("STATUS.tsv", k))
    for p in root.glob("telemetry.db*"):
        if p.is_file():
            blob = p.read_bytes()
            for k in keys:
                if k.encode() in blob:
                    leaks.append((p.name, k))
    out_text = printed.getvalue()
    for k in keys:
        if k in out_text:
            leaks.append(("printed", k))
    assert not leaks, f"planted fake key leaked: {leaks}"


def test_api_job_is_stopped_once_its_running_cost_passes_its_job_cap(swarm_stack, tmp_path, fake_bin, monkeypatch):
    stack = swarm_stack({"apihaiku": lane(tool="opencode", model="api/m", gateway="api", cap=1,
                                          privacy="any", job_usd=2)}, schedule={"poll_s": 0.05})
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, run)
    healthy_host(monkeypatch, run)
    monkeypatch.setattr(run, "api_key", lambda path="~/secrets/a.key": "testkey")
    monkeypatch.setattr(run.pools, "api_key", lambda path="~/secrets/a.key": "testkey")
    fake_bin.add_runner_fakes('printf \'{"cost": 3.0}\\n\'; sleep 3; echo finished')
    repo = mkrepo(tmp_path / "repo")
    task = {"id": "costcap", "cwd": str(repo), "brief": "Do the api work.\n", "opts": {}}
    state, got, log = run.run("apihaiku", task)
    assert state == "fail cost_cap", (state, got, log)
    rows = [l.split("\t") for l in (root / "STATUS.tsv").read_text().splitlines()]
    assert any(r[1:4] == ["apihaiku", "costcap", "cost_cap"] and "$3.00 > job_usd $2" in " ".join(r) for r in rows), rows


def test_tidy_removes_clean_worktrees_and_never_loses_work(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({
        "plain": lane(tool="opencode", model="test/plain", gateway="test", cap=1, privacy="any"),
    }, repos={"workspace": str(tmp_path / "workspace"), "public": [str(tmp_path / "repo")]},
       tidy={"min_free_pct": 0, "work_max_gb": 1000, "load_max": 1e9})
    root = stack.root
    from swarm import ops_loop as o
    point_root(root, o)
    monkeypatch.setattr(o, "post", lambda st, to, text: True)

    repo = mkrepo(tmp_path / "repo")
    when = time.time() - 3 * 3600

    def wt(name, merged=False, dirty=False):
        w = root / "work" / name
        git(repo, "worktree", "add", "-q", "-b", f"lane/{name}-swarm", str(w))
        commit(w, name, when)
        if merged:
            git(repo, "merge", "--no-ff", "-q", "-m", f"merge {name}", f"lane/{name}-swarm")
        if dirty:
            (w / "a.txt").write_text("dirty work\n")
        age_tree(w, when)
        return w

    merged = wt("merged", merged=True)
    dirty = wt("dirty", dirty=True)
    unmerged = wt("unmerged")
    running = wt("running")
    proc = subprocess.Popen(["sleep", "60"], cwd=str(running))
    try:
        time.sleep(0.2)
        o.tidy({}, dry=False)
    finally:
        proc.kill()
        proc.wait()

    assert not merged.exists(), "clean merged worktree must be removed"
    assert dirty.exists(), "tidy removed a dirty worktree"
    assert running.exists(), "tidy removed a worktree of a running job"
    assert git(repo, "rev-parse", "--verify", "lane/unmerged-swarm"), "a clean worktree may go, its unlanded branch never"


def test_priority_projects_are_taken_before_other_work(swarm_stack, tmp_path):
    stack = swarm_stack({"deepseek": lane(tool="opencode", model="test/m", gateway="test", cap=1,
                                          privacy="any")})
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, run)
    ordinary_repo = mkrepo(tmp_path / "ordinary")
    priority_repo = mkrepo(tmp_path / "repo-a")

    _put(root / "queue", "ordinary", ordinary_repo, "Ordinary work.", age=120)
    _put(root / "queue", "priority-project", priority_repo, "Priority project work.", age=30)
    task = run.take("deepseek")
    assert task and task["id"] == "priority-project", "priority project must be taken before ordinary work"
    _clear_taken(run, root)

    _put(root / "queue", "low-pri", ordinary_repo, "Low priority work.", extra="priority: 1\n", age=120)
    _put(root / "queue", "high-pri", ordinary_repo, "High priority work.", extra="priority: 9\n", age=30)
    task = run.take("deepseek")
    assert task and task["id"] == "high-pri", "higher priority brief must be taken before older lower work"
    _clear_taken(run, root)


def test_failing_check_ends_as_a_failure_after_one_retry(swarm_stack, tmp_path, fake_bin, monkeypatch):
    """22 Dec: a brief whose check could not pass ran 24 times in a day, with commits every time."""
    stack = swarm_stack({n: lane(tool="opencode", model=f"test/{n}", gateway=n, cap=1) for n in ("one", "two", "three")})
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, run)
    healthy_host(monkeypatch, run)
    monkeypatch.setattr(run, "api_key", lambda path=None: "testkey")
    monkeypatch.setattr(run.pools, "api_key", lambda path=None: "testkey")
    fake_bin.add_runner_fakes('echo x >> work.txt; git add work.txt; git -c user.name=t -c user.email=t@t commit -qm work; echo ok')
    repo = mkrepo(tmp_path / "repo")
    _put(root / "queue", "loop", repo, "Do the work.", extra="check: test ! -f work.txt\n")

    class Clock:   # the worker's waits pass at once; it stops after a while with nothing left to do
        ahead = naps = 0
        def __getattr__(self, name): return getattr(time, name)
        def time(self): return time.time() + self.ahead
        def sleep(self, seconds):
            if seconds >= 5:
                self.ahead += seconds; self.naps += 1
                if self.naps > 40: (root / "STOP").write_text("")
            else:
                time.sleep(.02)
    for name in ("one", "two", "three"):
        with monkeypatch.context() as m:
            clock = Clock()
            for mod in (run, *run._OWNERS, run._jobproc, run._brief):
                if hasattr(mod, "time"): m.setattr(mod, "time", clock)
            run.worker(name)
        (root / "STOP").unlink()
    rows = [l.split("\t") for l in (root / "STATUS.tsv").read_text().splitlines()]
    starts = [r[2] for r in rows if r[3] == "start" and r[2].startswith("loop")]
    assert starts == ["loop", "loop-retry"], rows
    assert [r[2] for r in rows if r[3] == "fail check_failed"] == ["loop", "loop-retry"], rows
    assert not [p.name for p in (root / "queue").glob("loop*")]


def test_job_not_process_group_leader_and_kill_job_uses_scope_or_pid(swarm_stack, monkeypatch):
    import signal
    import sys
    from conftest import REPO

    assert "start_new_session=True" not in (REPO / "src" / "swarm" / "core" / "runner.py").read_text(), "runner.py must not spawn jobs as session leaders"
    assert "start_new_session=True" not in (REPO / "src" / "swarm" / "core" / "worker.py").read_text(), "worker.py must not spawn jobs as session leaders"

    stack = swarm_stack({"hamster": lane(tool="hamster", model="test/h", gateway="test", cap=1)})
    run = stack.load("run")
    p = run.job_popen([sys.executable, "-c", "import time; time.sleep(30)"], stdout=subprocess.DEVNULL)
    try:
        assert os.getpgid(p.pid) != p.pid, "job pid is a process-group id"
        with pytest.raises(ProcessLookupError):
            os.killpg(p.pid, signal.SIGTERM)
        time.sleep(0.1)
        assert p.poll() is None, "a stale killpg to the job's pid killed it"
        run.kill_job(p, None)
        assert p.wait(timeout=5) == -signal.SIGKILL, "kill_job must still kill an API-tool job by pid"
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()

    class FakeProc:
        def __init__(self):
            self.killed = False
        def kill(self):
            self.killed = True

    calls, real_run = [], run.subprocess.run
    monkeypatch.setattr(run.subprocess, "run", lambda *a, **k: (calls.append(a[0]), real_run(["true"]))[1])
    fp = FakeProc()
    run.kill_job(fp, run.scope_name("probe:scope/job"))
    assert calls == [["systemctl", "--user", "kill", "--signal=SIGKILL", run.scope_name("probe:scope/job") + ".scope"]], calls
    assert fp.killed, "kill_job must also kill the job process itself"
    assert run.job_unit("hamster", {"id": "x"}) is None, "API tools have no scope"


def test_job_end_kills_its_reparented_detached_children_only(swarm_stack, tmp_path):
    import sys

    def alive(pid):
        try: return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError: return False

    stack = swarm_stack({"hamster": lane(tool="hamster", model="test/h", gateway="test", cap=1)})
    run = stack.load("run")
    script = ("import subprocess, sys; "
              "c = subprocess.Popen(['setsid', 'sleep', '300']); open(sys.argv[1], 'w').write(str(c.pid))")
    pids = {}
    for tid in ("fake-job-a", "fake-job-b"):
        pf = tmp_path / f"{tid}.pid"
        fake = run.job_popen([sys.executable, "-c", script, str(pf)], env={**os.environ, "SWARM_JOB": tid}, stdout=subprocess.DEVNULL)
        assert fake.wait(timeout=30) == 0
        pids[tid] = int(pf.read_text())
    try:
        assert alive(pids["fake-job-a"]) and alive(pids["fake-job-b"]), "the setsid children should be running"
        run.reap_job("fake-job-a")
        time.sleep(0.2)
        assert not alive(pids["fake-job-a"]), "job end must kill the job's reparented detached child"
        assert alive(pids["fake-job-b"]), "job end must not kill another job's process"
    finally:
        run.reap_job("fake-job-a"); run.reap_job("fake-job-b")


def test_run_attempt_reaps_detached_child_after_kill_job(swarm_stack, tmp_path, monkeypatch):
    import sys
    from conftest import point_root

    def alive(pid):
        try: return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError: return False

    stack = swarm_stack({"hamster": lane(tool="hamster", model="test/h", gateway="test", cap=1)})
    run = stack.load("run")
    from swarm.core import execute, worker
    point_root(stack.root, run, worker, execute)
    tid, pidfile = "attempt-job", tmp_path / "detached.pid"

    class Proc:
        pid = None
        killed = False
        def wait(self, timeout=None): return 0
        def poll(self): return 0
        def kill(self): self.killed = True

    proc = Proc()

    def fake_popen(cmd, **kw):
        script = ("import subprocess, sys; "
                  "c = subprocess.Popen(['setsid', 'sleep', '300']); open(sys.argv[1], 'w').write(str(c.pid))")
        subprocess.run([sys.executable, "-c", script, str(pidfile)], env={**os.environ, "SWARM_JOB": tid}, check=True)
        return proc

    class Sampler:
        def __init__(self, pid): self.mem_kb, self.cpu_s, self.oom = 0, 0.0, 0
        def start(self): pass
        def stop(self): pass

    monkeypatch.setattr(worker, "job_popen", fake_popen)
    monkeypatch.setattr(worker, "ResSampler", Sampler)
    log = stack.root / "out" / f"{tid}.plain.log"
    conf = lane(tool="hamster", model="test/h", gateway="test", cap=1)
    spec = {"env": {}, "model": "test/h", "variant": None, "tool": "hamster", "L": conf,
            "cmd": ["fake"], "unit": None, "mem": None, "tier_plans": [], "base_env": {}, "log": log}
    task = {"id": tid, "cwd": str(tmp_path), "brief": "Do the thing.\n", "opts": {}}
    pid = None
    try:
        result, early = worker._run_attempt("hamster", task, None, str(tmp_path), task["brief"], spec, 10)
        pid = int(pidfile.read_text())
        assert early is None and result[1] == 0
        assert proc.killed, "_run_attempt must still call kill_job on the job process"
        for _ in range(50):
            if not alive(pid): break
            time.sleep(0.05)
        assert not alive(pid), "_run_attempt must reap the job's detached SWARM_JOB child after kill_job"
    finally:
        if pid is None and pidfile.exists(): pid = int(pidfile.read_text())
        if pid is not None:
            try: os.kill(pid, signal.SIGKILL)
            except OSError: pass
        worker.reap_job(tid)


def test_public_nongit_inside_listed(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"plain": lane()})
    run = stack.load("run")
    (tmp_path / "film" / "crew").mkdir(parents=True)
    monkeypatch.setattr(run, "repo_path", lambda *a, **k: "")
    monkeypatch.setattr(run.claim, "repo_path", lambda *a, **k: "")
    monkeypatch.setattr(run, "PUBLIC", [str(tmp_path / "film")])
    monkeypatch.setattr(run, "SAFE", [])
    assert run.public(str(tmp_path / "film" / "crew"))
    assert not run.public(str(tmp_path))


def test_tier_orders_take_and_a_round_sweep_waits_while_a_first_desk_brief_waits(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"plain": lane()})
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    _put(root / "queue", "hunt-foo-r3", repo, "Round sweep.", age=300)
    _put(root / "queue", "ordinary-1", repo, "Ordinary work.", age=200)
    _put(root / "queue", "desk-a-x", repo, "First desk work.", age=20)
    seen = []
    real = run.tier_of
    def spy(f, waiting0=False, text=None):
        t = real(f, waiting0, text)
        if f.stem.startswith("hunt-"): seen.append((waiting0, t))
        return t
    monkeypatch.setattr(run, "tier_of", spy)
    monkeypatch.setattr(run.claim, "tier_of", spy)
    task = run.take("plain")
    assert task and task["id"] == "desk-a-x", "tier-0 desk brief must be taken before older work and sweeps"
    assert (True, 2) in seen, f"round sweep was not held behind waiting tier-0 briefs: {seen}"
    _clear_taken(run, root)


def test_a_queued_brief_has_a_tier_in_the_command_line_too(monkeypatch):
    """`swarm add` and `swarm status ID` load claim without the runner; a crash there hid every queue position."""
    from swarm.core import claim
    monkeypatch.setattr(claim, "_run", None)
    assert claim.tier_of(pathlib.Path("foo-1217.md"), text="cwd: /w/o\nlane: any\nDo it.\n") == 1


def test_tier_of_priority_and_header_override(swarm_stack, tmp_path):
    stack = swarm_stack({"plain": lane()})
    run = stack.load("run")

    def mk(name, cwd="/x", extra=""):
        f = tmp_path / f"{name}.md"
        f.write_text(f"cwd: {cwd}\nlane: any\n{extra}do it\n")
        return f

    k, s, p = mk("desk-a-scalp-1217"), mk("desk-b-x", "/w/repo-a"), mk("edge-repo-b-t12170-cont", "/w/repo-b")
    g, rv, o = mk("hunt-foo-r3"), mk("rv-bar"), mk("plain-1217", "/w/other")
    assert [run.tier_of(f) for f in (k, s, p, o)] == [0, 0, 0, 1]
    assert run.tier_of(g) == 1 and run.tier_of(rv) == 1
    assert run.tier_of(g, True) == 2 and run.tier_of(rv, True) == 1
    assert run.tier_of(mk("rv3-bar"), True) == 1
    assert run.tier_of(mk("hunt-zz-r3", "/w/repo-b", "tier: 0\n"), True) == 0
    assert run.tier_of(mk("foo-1217", "/w/o", "tier: 2\n")) == 2


def test_paid_guard_counts_an_estimate_for_a_job_with_no_cost(tmp_path, monkeypatch):
    import types
    from swarm.addons import operator as op

    day = time.strftime("%Y-%m-%d", time.gmtime())
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT, lane TEXT, ended TEXT, cost_usd REAL, cost_source TEXT)")
    con.executemany("INSERT INTO jobs VALUES (?, 'paid', ?, ?, ?)",
                    [("a", day + "T00:00Z", 6.0, "reported"), ("b", day + "T00:00Z", None, "unknown")])
    con.commit()
    con.close()
    conf = {"lanes": {"paid": lane(billing="payg", paid=True, price_in=0.1, price_out=0.4)}, "tick": {"daily_usd": 10}}
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False,
        sw=types.SimpleNamespace(load=lambda: conf),
        telemetry_file=lambda r: r / "telemetry.db",
        tele=lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db)),
        jload=lambda p, d={}: d,
        put=lambda name, text: (tmp_path / name).write_text(text),
        flag=lambda *a: None,
    )
    env._usd = lambda v, d: op._usd(v, d, env=env)
    env.is_paid = lambda l, L, s=None: op.is_paid(l, L, s, env=env)
    env.is_promo = lambda l, L: op.is_promo(l, L, env=env)
    env.balance_usd = lambda r, g, **k: op.balance_usd(r, g, env=env, **k)
    env.under_floor = lambda L, l, r: op.under_floor(L, l, r, env=env)
    env.day_spend = lambda c, d, lanes=None: op.day_spend(c, d, lanes, env=env)
    env.paid_stops = lambda lanes, s, tick, r: op.paid_stops(lanes, s, tick, r, env=env)
    assert op.paid_guard({}, env=env).startswith("STOPPED"), "6 reported + 6 estimated is over the $10 day"
    conf["tick"]["daily_usd"] = 100
    assert not op.paid_guard({}, env=env)
    monkeypatch.setenv("SWARM_ROUTING", str(tmp_path / "routing.json"))
    (tmp_path / "burn-tier").write_text(json.dumps({"tier": "low", "numbers": {"paid_usd_day": 10}}))
    assert op.paid_guard({}, env=env).startswith("STOPPED"), "the burn tier lowers the day limit"
    conf["lanes"]["paid"]["daily_usd"] = 100
    assert op.paid_guard({}, env=env).startswith("STOPPED"), "and a lane's own"
    (tmp_path / "burn-tier").unlink()
    assert not op.paid_guard({}, env=env)
    conf["tick"]["daily_usd"] = None; del conf["lanes"]["paid"]["daily_usd"]
    (tmp_path / "burn-tier").write_text(json.dumps({"tier": "low", "numbers": {"paid_usd_day": 5}}))
    op.paid_guard({}, env=env)
    assert json.loads((tmp_path / "PAID_STOP.json").read_text())["limit"] == {"paid": 5}, "and the built-in $10"


def test_hunt_and_sec_never_queue_on_a_private_repo_without_a_private_capable_lane(swarm_stack, monkeypatch, tmp_path):
    stack = swarm_stack({"pub": lane(privacy="public")}, kinds={"scan": ["pub"]})
    fill = stack.load("swarm.fill")
    monkeypatch.setattr(fill, "CONF", {"repos": {"extra_private": [str(tmp_path / "secret")]}, "kinds": {"scan": ["pub"]},
                                       "lanes": {"pub": {"privacy": "public"}}})
    assert fill.private_ok("hunt", str(tmp_path / "secret") + "/") is False
    assert fill.private_ok("sec", str(tmp_path / "secret")) is False
    assert fill.private_ok("hunt", str(tmp_path / "other")) is True
    fill.CONF["lanes"]["pub"]["privacy"] = "any"
    assert fill.private_ok("hunt", str(tmp_path / "secret")) is True


def test_a_provider_failure_reason_is_a_code_and_never_repeats_the_provider_text():
    from swarm.app import tools
    for text in ('hamster: ask x ended failed: {"failure":{"code":"model_call_unavailable"},"text":"SECRET"}',
                 "hamster: HTTP 401 on read: SECRET", "raw SECRET"):
        assert "SECRET" not in tools.of("hamster").failure(1, text)


def test_parallel_task_respects_rv_and_opt_out(swarm_stack, tmp_path):
    stack = swarm_stack({"plain": lane()}, repos={"parallel": True})
    stack.load("run")
    from swarm.core import claim
    repo = mkrepo(tmp_path / "repo")
    assert claim.parallel_task({"id": "feat-1", "cwd": str(repo), "opts": {}}) is True
    assert claim.parallel_task({"id": "rv-feat-1", "cwd": str(repo), "opts": {}}) is False
    assert claim.parallel_task({"id": "feat-1", "cwd": str(repo), "opts": {"parallel": "no"}}) is False


def test_take_does_not_invent_queue_or_backlog_holds(swarm_stack, tmp_path):
    stack = swarm_stack({"plain": lane(cap=2)})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    (root / "LAND_READY.tsv").write_text("".join(f"repo\tlane/b{i}-swarm\tREADY\n" for i in range(50)))
    for i in range(6):
        _put(root / "queue", f"job-{i}", repo, f"Work item {i}.", age=60)
    task = run.take("plain")
    assert task is not None and task["id"].startswith("job-"), "READY backlog and queue depth must never hold take()"
    _clear_taken(run, root)


def test_testguard_blocks_writes_to_live_swarm_and_config(tmp_path, monkeypatch):
    import testguard
    monkeypatch.setattr(testguard, "CONFIG", "/var/lib/fake-crss-config")
    cfg_target = os.path.join(testguard.CONFIG, "routing.json")
    assert testguard.protected(cfg_target) is True
    assert testguard.protected(str(tmp_path / "ok.txt")) is False
    before = len(testguard.HITS)
    with pytest.raises(PermissionError):
        testguard.hook("open", (cfg_target, "w", os.O_WRONLY | os.O_CREAT))
    del testguard.HITS[before:]


def test_every_queue_gate_is_checked_and_cannot_starve_the_queue(swarm_stack, tmp_path, monkeypatch):
    """GATES_LOAD gates (host load, host jobs, repo cap, write-set overlap, peer yield, payg yield), eff_cap,
    over twice Go, box first and api review retry: a gated brief waits while an eligible one still starts,
    and the gated one starts once its gate clears (or another lane starts it, so no gate starves the queue)."""
    now = time.time()
    checked = []

    # host load: with the host floor in use a host-only brief waits and ordinary work is not held; it starts when a floor slot frees, however long the load lasts
    st = swarm_stack({"host": lane(tool="opencode", model="h/m", gateway="h", cap=2, privacy="any")})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    monkeypatch.setattr(run, "busy", [True]); run.HOST.update("abc")
    repo = mkrepo(tmp_path / "repo-host")
    _put(root / "queue", "host-only", repo, "Run journalctl on this host.", extra="where: host\nprivacy: private\n", age=600)
    _put(root / "queue", "plain", repo, "Do plain work.", age=600)
    t = run.take("host")
    assert t and t["id"] == "plain", "host load must not starve ordinary work behind a host-only brief"
    assert (root / "queue" / "host-only.md").exists()
    run.running.clear(); run.pools.active.clear()
    for p in (root / "taken").glob("*.md"): p.unlink()
    assert run.take("host") is None, "host-only brief waits while the host is held"
    run.HOST.discard("a")
    t = run.take("host")
    assert t and t["id"] == "host-only", "the hold is still on: a free floor slot starts the brief"
    # the runner's own claim under a real hold: the floor takes the host-only brief and leaves box work for a box
    from swarm.core import worker
    run.running.clear(); run.pools.active.update(host=0)
    for p in (root / "taken").glob("*.md"): p.unlink()
    monkeypatch.setattr(run, "host_busy", lambda: True); monkeypatch.setattr(run, "box_take", lambda *a: None)
    monkeypatch.setattr(run._offload, "host_busy", lambda: True); monkeypatch.setattr(run, "box_take", lambda *a: None)
    monkeypatch.setattr(run, "SPACING", 0)
    _put(root / "queue", "plain", repo, "Do plain work.", age=900)
    _put(root / "queue", "host-only", repo, "Run journalctl on this host.", extra="where: host\nprivacy: private\n", age=600)
    run.pools.look_after.clear(); run.start_due.clear()
    t = worker._claim("host", "h")
    assert t and t["id"] == "host-only" and t["host_floor"], t
    assert (root / "queue" / "plain.md").exists(), "a brief a box can run stays queued for one"
    assert not run.host_slot("host", "plain"), "only a floor job passes the hold"
    assert run.host_slot("host", "host-only", True, True) and not run.host_slot("host", "next", True, True), "the floor holds three"
    run.pools.look_after.clear(); run.start_due.clear()
    assert worker._claim("host", "h") is None, "the floor is full: the load hold applies again"
    run.HOST.clear(); monkeypatch.setattr(run, "mem_avail", lambda: 1_000)
    run.HOST.clear(); monkeypatch.setattr(run._offload, "mem_avail", lambda: 1_000)
    assert not run.host_slot("host", "host-only", True, True), "low memory still holds"
    checked.append("host load")

    # host jobs: a full host waits only host-only briefs; ordinary work is still taken and the brief starts when a slot frees
    st = swarm_stack({"host": lane(tool="opencode", model="h/m", gateway="h", cap=2, privacy="any")})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    monkeypatch.setattr(run, "host_full", lambda: True)
    monkeypatch.setattr(run._offload, "host_full", lambda: True)
    repo = mkrepo(tmp_path / "repo-hjobs")
    _put(root / "queue", "host-only", repo, "Run journalctl on this host.", extra="where: host\nprivacy: private\n", age=600)
    _put(root / "queue", "plain", repo, "Do plain work.", age=600)
    t = run.take("host")
    assert t and t["id"] == "plain", "a full host must not starve ordinary work"
    run.running.clear(); run.pools.active.clear()
    for p in (root / "taken").glob("*.md"): p.unlink()
    monkeypatch.setattr(run, "host_full", lambda: False)
    monkeypatch.setattr(run._offload, "host_full", lambda: False)
    t = run.take("host")
    assert t and t["id"] == "host-only", "the brief starts when a host job slot frees"
    checked.append("host jobs")

    # one writer in a checkout: another repo still starts, and the waiting writer starts once the checkout frees.
    # worktree jobs of one repo are not held by a count.
    st = swarm_stack({"one": lane(tool="opencode", model="1/m", gateway="g1", cap=2),
                      "two": lane(tool="opencode", model="2/m", gateway="g2", cap=2)})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    r1, r2 = mkrepo(tmp_path / "repo-cap1"), mkrepo(tmp_path / "repo-cap2")
    _put(root / "queue", "a1", r1, "Edit a.py.\n", extra="paths: a.py\n", age=600)
    assert run.take("one")["id"] == "a1"
    _put(root / "queue", "a2", r1, "Edit b.py.\n", extra="paths: b.py\n", age=600)
    _put(root / "queue", "other", r2, "Edit c.py.\n", extra="paths: c.py\n", age=600)
    t = run.take("two")
    assert t and t["id"] == "other", "one writer in a checkout must not starve another repo"
    assert (root / "queue" / "a2.md").exists()
    run.running.clear(); run.pools.active.clear()
    for p in (root / "taken").glob("*.md"): p.unlink()
    t = run.take("two")
    assert t and t["id"] == "a2", "the waiting writer starts once the checkout frees"
    st = swarm_stack({"one": lane(tool="opencode", model="1/m", gateway="g1", cap=2),
                      "two": lane(tool="opencode", model="2/m", gateway="g2", cap=2)},
                     repos={"parallel": True, "parallel_max": 1})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    rw = mkrepo(tmp_path / "repo-wt")
    _put(root / "queue", "w1", rw, "Edit a.py.\n", extra="paths: a.py\n", age=600)
    assert run.take("one")["id"] == "w1"
    _put(root / "queue", "w2", rw, "Edit b.py.\n", extra="paths: b.py\n", age=600)
    t = run.take("two")
    assert t and t["id"] == "w2", "a worktree job is not held by a per-repo count"
    checked.append("repo cap")

    # write-set overlap: overlapping writes wait, a non-overlapping brief starts, and the overlapping one starts after release
    st = swarm_stack({"one": lane(tool="opencode", model="1/m", gateway="g1", cap=2),
                      "two": lane(tool="opencode", model="2/m", gateway="g2", cap=2)},
                     repos={"parallel": True})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    r1 = mkrepo(tmp_path / "repo-ov")
    _put(root / "queue", "o1", r1, "Edit a.py.\n", extra="paths: a.py\n", age=600)
    assert run.take("one")["id"] == "o1"
    _put(root / "queue", "o2", r1, "Edit a.py again.\n", extra="paths: a.py\n", age=600)
    _put(root / "queue", "o3", r1, "Edit b.py.\n", extra="paths: b.py\n", age=600)
    t = run.take("two")
    assert t and t["id"] == "o3", "a write-set overlap must not starve non-overlapping work"
    assert (root / "queue" / "o2.md").exists()
    run.running.clear(); run.pools.active.clear()
    for p in (root / "taken").glob("*.md"): p.unlink()
    t = run.take("two")
    assert t and t["id"] == "o2", "the overlapping brief starts after the writer finishes"
    checked.append("write-set overlap")

    # peer yield: a starved peer gets first look when able; if it cannot start the brief, the yielding lane takes it
    st = swarm_stack({
        "fw": {**lane(model="fw/m", gateway="fw", cap=6), "pool": "dsflash", "reset": "daily", "budget_jobs": 5000},
        "cc": {**lane(model="cc/m", gateway="cc", cap=4, privacy="public"), "pool": "dsflash", "reset": "daily", "budget_jobs": 40},
    })
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    repo = mkrepo(tmp_path / "repo-peer")
    con = sqlite3.connect(root / "telemetry.db")
    con.execute("CREATE TABLE jobs (lane TEXT, ended TEXT)")
    ended = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now - 3600))
    con.executemany("INSERT INTO jobs VALUES (?,?)", [(l, ended) for l, n in (("fw", 222), ("cc", 5)) for _ in range(n)])
    con.commit(); con.close()
    iso = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now))
    (root / "METERS.md").write_text(f"fw 5h=90% at={iso}\ncc 5h=5% at={iso}\n")
    assert run.pool_yield("fw") == "share" and "cc" in run.pool_fair("fw", now)[3]
    _put(root / "queue", "peer", repo, "Do private work.", extra="privacy: private\n", age=60)
    run.running.clear(); run.pools.active["fw"] = 0
    t = run.take("fw")
    assert t and t["id"] == "peer", "a starved peer that cannot take a private brief must not starve the yielding lane"
    checked.append("peer yield")

    # payg yield: a plan lane with room gets first look; when the plan lane is at cap, the payg lane takes the brief
    st = swarm_stack({
        "plan": lane(model="p/m", gateway="pg", cap=1, billing="plan", privacy="any"),
        "payg": lane(model="q/m", gateway="qg", cap=1, billing="payg", privacy="any"),
    })
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    repo = mkrepo(tmp_path / "repo-payg")
    _put(root / "queue", "payg-job", repo, "Do the work and test it.", age=60)
    assert run.take("payg") is None, "payg yields to an able plan lane"
    assert (root / "queue" / "payg-job.md").exists()
    run.pools.active["plan"] = run.pools.cap["plan"] = 1
    t = run.take("payg")
    assert t and t["id"] == "payg-job", "payg takes the brief when the plan lane is at cap"
    checked.append("payg yield")

    # eff_cap: a quota window's cap multiplier never zeroes a positive cap; the lane still takes work
    st = swarm_stack({"q": {**lane(model="q/m", gateway="qg", cap=4, privacy="any"),
                            "pool": "p", "reset": "daily", "budget_jobs": 100,
                            "windows": [{"days": "all", "utc": "00:00-24:00", "cap_mult": 0.01}]}})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    assert run.eff_cap("q") == 1, "a cap multiplier must never close a lane to zero"
    repo = mkrepo(tmp_path / "repo-effcap")
    _put(root / "queue", "eff", repo, "Do the work and test it.", age=60)
    t = run.take("q")
    assert t and t["id"] == "eff", "the lane at its floored effective cap still takes the queued brief"
    checked.append("eff_cap")

    # over twice Go: a plan lane over twice Go's jobs refuses the brief, but Go can start it; a pinned brief,
    # one over 30 min old, or one Go cannot start is released to the plan lane so no brief is left waiting
    st = swarm_stack({
        "go": lane(model="go/gpt", gateway="go", cap=2, pool="p", plan_usd=20, budget_jobs=4, reset="rolling:18000", privacy="any"),
        "fw": lane(model="fw/m", gateway="fw", cap=4, pool="p", plan_usd=5, budget_jobs=4, reset="rolling:18000", privacy="any"),
    })
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    repo = mkrepo(tmp_path / "repo-overgo")
    _put(root / "queue", "og", repo, "Do the work and test it.", age=60)
    body = "Do the work and test it."
    run.pools.active["go"] = 0; run.pools.active["fw"] = 1
    assert run.lane_refuses_brief("fw", "og", "any", str(repo), body, {}, False, 1, 60) == "over twice Go"
    assert run.lane_refuses_brief("go", "og", "any", str(repo), body, {}, False, 1, 60) == "", "Go can start the brief the plan lane refused"
    assert run.take("fw") is None and run.refuse_why.get("fw") == "quota"   # take() logs the over-twice-Go gate as quota
    assert (root / "queue" / "og.md").exists()
    assert run.lane_refuses_brief("fw", "og", "fw", str(repo), body, {}, False, 1, 60) == "", "a pinned brief is released"
    assert run.lane_refuses_brief("fw", "og", "any", str(repo), body, {}, False, 1, 1801) == "", "a brief over 30 min is released"
    run.pools.active["go"] = 2
    assert run.lane_refuses_brief("fw", "og", "any", str(repo), body, {}, False, 1, 60) == "", "a brief Go cannot start is released"
    assert run.take("fw")["id"] == "og", "the released brief is taken, not starved"
    run.running.clear(); run.pools.active.clear()
    for p in (root / "taken").glob("*.md"): p.unlink()
    checked.append("over twice Go")

    # box first: a devin lane leaves any work to a box-capable lane; that lane still starts the brief
    st = swarm_stack({"dev": lane(tool="devin", model="swe-2-1-max", gateway="d", cap=1, privacy="any"),
                      "boxer": lane(model="f/m", gateway="g", cap=1, privacy="any")})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    monkeypatch.setattr(run, "box_slot_free", lambda: True)
    monkeypatch.setattr(run._offload, "box_slot_free", lambda: True)
    monkeypatch.setattr(run, "boxes_configured", lambda: True)
    repo = mkrepo(tmp_path / "repo-boxfirst")
    _put(root / "queue", "bf", repo, "Fix a.txt and commit.", age=60)
    assert run.lane_refuses_brief("dev", "bf", "any", str(repo), "Fix a.txt and commit.", {}, False, 1, 60) == "box first"
    assert run.take("dev") is None and run.refuse_why.get("dev") == "box first"
    assert (root / "queue" / "bf.md").exists()
    assert run.take("boxer")["id"] == "bf", "a box-first refusal must not starve the box-capable lane"
    run.running.clear(); run.pools.active.clear()
    for p in (root / "taken").glob("*.md"): p.unlink()
    checked.append("box first")

    # api review retry: an api lane refuses a verdictless review retry; a non-api lane still starts it
    st = swarm_stack({"hamster": lane(tool="hamster", model="h/m", gateway="h", cap=1, privacy="any"),
                      "free": lane(model="f/m", gateway="g", cap=1, privacy="any")})
    run = st.load("run"); root = st.root; point_root(root, run); healthy_host(monkeypatch, run)
    repo = mkrepo(tmp_path / "repo-apirv")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("x = 1\n")
    git(repo, "add", "a.py"); git(repo, "commit", "-qm", "add a.py")
    body = f"Independent review of commits {base[:10]}..HEAD in this repo.\n"
    _put(root / "queue", "rv-x-retry", repo, body, age=60)
    assert run.lane_refuses_brief("hamster", "rv-x-retry", "any", str(repo), body, {}, True, 1, 60) == "needs a lane with a checkout"
    assert run.take("hamster") is None and run.refuse_why.get("hamster") == "needs a lane with a checkout"
    assert (root / "queue" / "rv-x-retry.md").exists()
    assert run.take("free")["id"] == "rv-x-retry", "an api-review-retry refusal must not starve a non-api lane"
    checked.append("api review retry")

    assert checked == ["host load", "host jobs", "repo cap", "write-set overlap", "peer yield", "payg yield", "eff_cap",
                       "over twice Go", "box first", "api review retry"]

def test_a_box_denied_devin_lane_under_a_load_hold_leaves_box_work_and_takes_host_work(swarm_stack, tmp_path, monkeypatch):
    """12-26: devinhaiku (tool devin, cannot use a box) started 199 host jobs, 80 of them since 06Z under 'start hold: high load'."""
    st = swarm_stack({
        "devin": lane(tool="devin", model="swe-2-1-max", gateway="devin", cap=2),
        "devinhaiku": lane(tool="devin", model="haiku", gateway="devinclaude", cap=1),
        "boxer": lane(model="f/m", gateway="g", cap=1),
    }, tick={"offload_load": 4, "offload_jobs": 99, "daily_usd": 10, "devin_floor": 2, "host_floor": 3},
        schedule={"host_jobs": 12, "load_stop": 18, "load_resume": 14})
    r, worker = st.load("run"), st.load("swarm.core.worker")
    repo = mkrepo(tmp_path / "repo-devinhold")
    monkeypatch.setattr(os, "getloadavg", lambda: (44.0, 44.0, 44.0))
    monkeypatch.setattr(r, "mem_avail", lambda: 64_000_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 64_000_000)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    assert r.box_block_reason("devinhaiku") and not r.box_block_reason("boxer")
    _put(r.QUEUE, "box-work", repo, "Do box work and commit.", age=120)
    _put(r.QUEUE, "host-only", repo, "Do host work.", extra="where: host\nprivacy: private\n", age=60)
    r.pools.active.update(devinhaiku=0, boxer=0); r.pools.look_after.clear(); r.start_due.clear(); r.HOST.clear()
    assert r.host_hold("devinhaiku") is False, "a host-only lane under its floor keeps starting under load"
    t = worker._claim("devinhaiku", "devinhaiku")
    assert t, "the host-only lane takes a waiting brief under the floor"
    r.pools.active.update(devinhaiku=2, devin=0)
    assert r.host_hold("devinhaiku") is True, "at the floor a high load holds it, so starts stay bounded"
    r.pools.active.update(devinhaiku=0, devin=0)
    assert r.host_hold("devin") is False, "the devin lane keeps its floor unchanged"
    r.pools.active["devin"] = 2
    assert r.host_hold("devin") is True


def test_worktree_guards_own_work_and_other_repos(swarm_stack, tmp_path):
    stack = swarm_stack({"plain": lane()})
    root = stack.root
    run = stack.load("run")
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    task = {"id": "escape", "cwd": str(repo), "brief": "b", "opts": {"worktree": "../../escape"}}
    with pytest.raises(RuntimeError, match="is outside"):
        run.worktree(task)
    other = mkrepo(tmp_path / "other")
    wt = root / "work" / "share"
    git(repo, "worktree", "add", "-q", "-b", "lane/share-swarm", str(wt))
    task2 = {"id": "share", "cwd": str(other), "brief": "b", "opts": {"worktree": "share"}}
    with pytest.raises(RuntimeError, match="belongs to another repo"):
        run.worktree(task2)
    mine = tmp_path / "mine"   # someone's own checkout, on the branch the brief names, with unsaved work
    git(repo, "worktree", "add", "-q", "-b", "feature", str(mine))
    (mine / "notes.txt").write_text("unsaved\n")
    with pytest.raises(RuntimeError, match="checked out outside"):
        run.worktree({"id": "ext", "cwd": str(repo), "brief": "b", "opts": {"branch": "feature"}})
    with pytest.raises(RuntimeError, match="checked out outside"):
        run.worktree({"id": "ext", "cwd": str(mine), "brief": "b", "opts": {"branch": "feature"}})   # named by the brief, but unsaved work in it
    (mine / "notes.txt").unlink()
    with pytest.raises(RuntimeError, match="checked out outside"):
        run.worktree({"id": "ext", "cwd": str(repo), "brief": "b", "opts": {"branch": "feature"}})


def test_a_review_leaves_the_branch_alone_while_a_landing_pass_runs(swarm_stack, tmp_path):
    from swarm.core.landing import state
    stack = swarm_stack({"plain": lane()})
    root, run = stack.root, stack.load("run")
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    wt = root / "work" / "a"
    git(repo, "worktree", "add", "-q", "-b", "lane/a-swarm", str(wt))
    for d, name in ((wt, "a.txt"), (repo, "m.txt")):
        (d / name).write_text("x\n")
        git(d, "add", "-A")
        git(d, "commit", "-qm", name)
    old = git(repo, "rev-parse", "lane/a-swarm")
    task = lambda: {"id": "rv-a", "cwd": str(wt), "brief": "Review commits abc..HEAD", "opts": {}}
    held = state.try_lock(root / ".train.lock")
    assert run.review_rebase(task(), str(repo)) is None
    assert git(repo, "rev-parse", "lane/a-swarm") == old
    held.close()
    assert run.review_rebase(task(), str(repo)) == "lane/a-swarm"
    assert git(repo, "rev-parse", "lane/a-swarm") != old


def test_a_second_import_adds_no_second_audit_hook(monkeypatch):
    added = []
    monkeypatch.setattr(sys, "addaudithook", added.append)
    monkeypatch.delitem(sys.modules, "testguard", raising=False)
    importlib.import_module("testguard").install()
    assert not added


def test_check_env_strips_swarm_only_keys_and_keeps_the_rest(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    for k in ("SWARM_ROOT", "SWARM_ROUTING", "CRSS_SESSION", "AGENT37_API_KEY", "OPENCODE_API_KEY",
              "AGENT", "DEVIN_DELEGATE_TIMEOUT", "NOTIFY_SOCKET"):
        monkeypatch.setenv(k, "x")
    env = run.check_env()
    assert not {"SWARM_ROOT", "SWARM_ROUTING", "CRSS_SESSION", "AGENT37_API_KEY", "OPENCODE_API_KEY",
                "AGENT", "DEVIN_DELEGATE_TIMEOUT", "NOTIFY_SOCKET"} & set(env)
    assert env.get("PATH") == "/usr/bin:/bin"   # a key the check needs is kept


def test_run_check_runs_the_check_in_its_own_temp_dir(tmp_path):
    """The check subprocess gets a short-lived swarm-check-* TMPDIR/TEMP/TMP, gone when it ends."""
    where = tmp_path / "where"; where.mkdir()
    rc, text = run.run_check('echo "$TMPDIR|$TEMP|$TMP"', str(where), {})
    assert rc == 0
    d = text.strip().split("|")[0]
    assert d and d == text.strip().split("|")[1] == text.strip().split("|")[2]
    import os
    assert os.path.basename(d).startswith("swarm-check-")
    assert not os.path.exists(d)
