"""End-to-end safety net for the swarm rewrite, run against today's code.

Hermetic: temporary dirs and routing config only, fake executables first on PATH, no network, no
live state, no real crss/bus/notify/systemctl calls.
"""
import contextlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import time

import pytest

from conftest import age_tree, commit, git, healthy_host, lane, mkrepo, point_root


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
    import ops_loop as o
    import run
    point_root(root, o, run)
    healthy_host(monkeypatch, run)
    monkeypatch.setattr(run, "api_key", lambda path="~/secrets/opencode_api.key": "testkey")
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
        m.setattr(run, "time", Clock())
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
    import run
    point_root(root, run)
    pubrepo = mkrepo(tmp_path / "pubrepo")
    privrepo = mkrepo(tmp_path / "private-repo")

    cases = [
        ("header", pubrepo, "", "privacy: private\nDo private work."),
        ("marker", pubrepo, "", "Read the Telegram note and do the work."),
        ("private-repo", privrepo, "", "Do the work in this private repo."),
    ]
    for name, repo, extra, body in cases:
        f = _put(root / "queue", name, repo, body, extra=extra)
        assert run.take("pub") is None, f"public-only lane took {name} brief"
        assert f.exists(), f"{name} brief must stay queued for a private-capable lane"
        task = run.take("any")
        assert task and task["id"] == name, f"private-capable lane did not take {name} brief"
        _clear_taken(run, root)


def test_planted_fake_key_never_reaches_out_status_telemetry_or_printed_output(swarm_stack, tmp_path,
                                                                                fake_bin, monkeypatch):
    stack = swarm_stack({"plain": lane(tool="opencode", model="test/plain", gateway="test", cap=1,
                                       privacy="any")})
    root = stack.root
    import datetime as dt
    import run
    from swarm.core import telemetry as tm
    point_root(root, run, tm)
    healthy_host(monkeypatch, run)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tm.OCDB = str(tmp_path / "missing-opencode.db")

    brief_key = "sk-live-briefleak1234567890"
    out_key = "sk-live-outputleak123456789"
    env_key = "sk-live-envleak12345678901"
    config_key = "sk-live-configkey1234567890"
    monkeypatch.setenv("SWARM_TEST_KEY", env_key)
    monkeypatch.setattr(run, "api_key", lambda path="~/secrets/opencode_api.key": config_key)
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


def test_tidy_removes_clean_worktrees_and_never_loses_work(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({
        "plain": lane(tool="opencode", model="test/plain", gateway="test", cap=1, privacy="any"),
    }, repos={"workspace": str(tmp_path / "workspace"), "public": [str(tmp_path / "repo")]},
       tidy={"min_free_pct": 0, "work_max_gb": 1000, "load_max": 1e9})
    root = stack.root
    import ops_loop as o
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
    import run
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
    import run
    point_root(root, run)
    healthy_host(monkeypatch, run)
    monkeypatch.setattr(run, "api_key", lambda path=None: "testkey")
    fake_bin.add_runner_fakes('echo x >> work.txt; git add work.txt; git -c user.name=t -c user.email=t@t commit -qm work; echo ok')
    repo = mkrepo(tmp_path / "repo")
    _put(root / "queue", "loop", repo, "Do the work.", extra="check: test ! -f work.txt\n")

    class Clock:   # the worker's waits pass at once; it stops after a while with nothing left to do
        ahead = naps = 0
        def __getattr__(self, name): return getattr(time, name)
        def time(self): return time.time() + self.ahead
        def sleep(self, seconds):
            time.sleep(.02)
            if seconds >= 5:
                self.ahead += seconds; self.naps += 1
                if self.naps > 40: (root / "STOP").write_text("")
    for name in ("one", "two", "three"):
        with monkeypatch.context() as m:
            m.setattr(run, "time", Clock())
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


def test_public_nongit_inside_listed(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"plain": lane()})
    run = stack.load("run")
    (tmp_path / "film" / "crew").mkdir(parents=True)
    monkeypatch.setattr(run, "repo_path", lambda *a, **k: "")
    monkeypatch.setattr(run, "PUBLIC", [str(tmp_path / "film")])
    monkeypatch.setattr(run, "SAFE", [])
    assert run.public(str(tmp_path / "film" / "crew"))
    assert not run.public(str(tmp_path))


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


def test_paid_guard_counts_an_estimate_for_a_job_with_no_cost(tmp_path):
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


def test_hunt_and_sec_never_queue_on_a_private_repo_without_a_private_capable_lane(swarm_stack, monkeypatch, tmp_path):
    stack = swarm_stack({"pub": lane(privacy="public")}, kinds={"scan": ["pub"]})
    fill = stack.load("fill")
    monkeypatch.setattr(fill, "CONF", {"repos": {"extra_private": [str(tmp_path / "secret")]}, "kinds": {"scan": ["pub"]},
                                       "lanes": {"pub": {"privacy": "public"}}})
    assert fill.private_ok("hunt", str(tmp_path / "secret") + "/") is False
    assert fill.private_ok("sec", str(tmp_path / "secret")) is False
    assert fill.private_ok("hunt", str(tmp_path / "other")) is True
    fill.CONF["lanes"]["pub"]["privacy"] = "any"
    assert fill.private_ok("hunt", str(tmp_path / "secret")) is True


def test_a_provider_failure_reason_is_a_code_and_never_repeats_the_provider_text():
    from swarm.boxes import offload
    for text in ('hamster: ask x ended failed: {"failure":{"code":"model_call_unavailable"},"text":"SECRET"}',
                 "hamster: HTTP 401 on read: SECRET", "raw SECRET"):
        assert "SECRET" not in offload.hamster_failure_reason(1, text)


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
