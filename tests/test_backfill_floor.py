# merged from test_bf_920_backfill_floor_1229.py
"""backfill is not capped at 30 briefs while the queue is below its floor with idle lanes."""
from types import SimpleNamespace

from swarm.core import queue, settings


def env_for(tmp_path, monkeypatch, queued, drain):
    monkeypatch.setitem(settings.SETTINGS, "site.asks_file", ("ASKS.md", ""))
    monkeypatch.setitem(settings.SETTINGS, "refill.enabled", (True, ""))
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True)
    added = []
    config = {"lanes": {"a": {"cap": 2}}, "schedule": {"total": 2}}
    env = SimpleNamespace(
        ROOT=root, QUALITY="", DRY=False, DRAFTS=root / "drafts", WS="", LEDGER=root,
        intake=lambda: ([], 0), queued_count=lambda supply=True: queued,
        read=lambda p: "", landed_file=lambda r: r / "landed.txt",
        open_rows=lambda: iter([("1", "t", "pytest test_x.py", "- [ ] 1 | d | fix parser | owner | pytest fixture | x")]),
        bounded=lambda rid, title, check, line: ("/w/repo", None),
        seen=lambda base, landed, repo: False,
        said_done=lambda base: None, row_work_exists=lambda repo, line: True,
        brief_text=lambda repo, rid, title, check: f"cwd: {repo}\nlane: any\ntask {rid}\n",
        add_brief=lambda bid, text: added.append(bid) or True,
        draft=lambda st, vague, gated=False: "",
        model_loop=lambda st, name, body: body(),
        sw=SimpleNamespace(load=lambda: config, status_rows=lambda h: [],
                           drain_rate=lambda h, root: drain),
        routing=SimpleNamespace(lane_quota=lambda *a, **k: {"windows": []}),
        pool_held=lambda *a, **k: False,
        git=lambda *a: "",
    )
    return env, added, config


def test_backfill_adds_work_below_the_floor_even_over_30_queued(tmp_path, monkeypatch):
    env, added, _ = env_for(tmp_path, monkeypatch, queued=40, drain=50)   # target 100, 40 queued
    line = queue.backfill({}, env=env)
    assert added and added[0].startswith("bf-1-"), line
    assert ">= 30" not in line, line


def test_backfill_keeps_its_30_limit_above_the_floor(tmp_path, monkeypatch):
    env, added, _ = env_for(tmp_path, monkeypatch, queued=40, drain=5)   # target 10, 40 queued
    line = queue.backfill({}, env=env)
    assert not added and ">= 30" in line, line


def test_draft_loop_runs_urgently_below_the_floor(tmp_path, monkeypatch):
    env, _, config = env_for(tmp_path, monkeypatch, queued=40, drain=50)
    env._queued = []
    env.loop_key = queue.loop_key
    env.loop_due = queue.loop_due
    env.log_line = lambda *a: None
    env.loop_outcome = lambda st, ids, now: ("pending" if ids else None, None)
    st = {"loops": {"model:draft": {"last": 20000, "step": 0}}}
    ran = lambda: env._queued.append("new") or "ran"
    assert queue.model_loop(st, "draft", ran, 20001, env=env) == "ran"

    env2, _, _ = env_for(tmp_path / "above", monkeypatch, queued=100, drain=50)
    env2.loop_key, env2.loop_due = queue.loop_key, queue.loop_due
    env2.log_line, env2.loop_outcome = lambda *a: None, lambda st, ids, now: (None, None)
    env2._queued = []
    st2 = {"loops": {"model:draft": {"last": 20000, "step": 0}}}
    assert queue.model_loop(st2, "draft", lambda: "ran", 20001, env=env2) is None

# merged from test_bf_standfill_zero_1228.py
"""(12-27): below the queue floor a stale sweep on a repo nothing changed since its last pass must still fill the empty queue."""
import importlib.util, os, re, subprocess, time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(cwd, *a):
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def _mkrepo(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("x" * 3000)
    _git(repo, "add", "-A")
    e = dict(os.environ, GIT_AUTHOR_DATE="2020-01-01T00:00:00Z", GIT_COMMITTER_DATE="2020-01-01T00:00:00Z")
    r = subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], capture_output=True, text=True, env=e)
    assert r.returncode == 0, r.stderr
    return repo


def _fill_module():
    spec = importlib.util.spec_from_file_location("fillmod_standfill", os.path.join(REPO, "src/swarm/fill.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def _root(tmp_path):
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True, exist_ok=True)
    return root


def test_stale_sweep_fills_the_empty_queue_below_the_floor(tmp_path):
    repo = _mkrepo(tmp_path)
    root = _root(tmp_path)
    now = time.time()
    done = root / "done" / "sec-repo-t122712.md"
    done.write_text("cwd: %s\nlane: any\nwork\n" % repo)
    t = now - 12 * 3600          # older than fill.swarm_repeat_h (6 h)
    os.utime(done, (t, t))
    fm = _fill_module()
    fm.ROOT = root
    fm.UNOWNED, fm.PRIVATE, fm.HOLD, fm.LANDING = set(), [], set(), []
    fm.ONLY, fm.OWNED, fm.ROUND = None, set(), "t1"
    fm.DUE = "sec:repo"
    queued = []
    class FakeSw:
        def dup_of(self, *a, **k): return False
        def cmd_add(self, ns): queued.append(ns.id); return True
        def header(self, b): return ("", "key")
    fm._swarm = lambda: FakeSw()
    fm.FLOOR = True            # standing_fill passes SWARM_SWEEP_FLOOR below the floor
    n = fm.add("sec-repo", str(repo), "any", "work")
    assert n == 1 and queued, "below the floor the stale sweep must queue"
    fm.FLOOR = False           # above the floor the no-new-commit rule still holds
    queued.clear()
    fm.add("sec-repo", str(repo), "any", "work")
    assert not queued, "no new commit: no repeat above the floor"


def test_a_landed_find_is_not_held_by_the_repeat_count_cooldown(tmp_path, monkeypatch):
    """Several finished sweeps since the last outside commit push sec's repeat window to 24 h;
    when the last sweep landed (a find), the loop reset means that cooldown must not hold real work."""
    repo = _mkrepo(tmp_path)
    root = _root(tmp_path)
    now = time.time()
    for i, age in enumerate((13, 10, 8), 1):
        f = root / "done" / f"sec-repo-t01010{i}.md"
        f.write_text("cwd: %s\nlane: any\nwork\n" % repo)
        t = now - age * 3600
        os.utime(f, (t, t))
    monkeypatch.delenv("SWARM_SWEEP_FOUND", raising=False)
    fm = _fill_module()
    fm.ROOT = root
    fm.UNOWNED, fm.PRIVATE, fm.HOLD, fm.LANDING = set(), [], set(), []
    fm.ONLY, fm.OWNED, fm.ROUND = None, set(), "t1"
    fm.DUE = "sec:repo"
    fm.FLOOR = True
    queued = []
    class FakeSw:
        def dup_of(self, *a, **k): return False
        def cmd_add(self, ns): queued.append(ns.id); return True
        def header(self, b): return ("", "key")
    fm._swarm = lambda: FakeSw()
    fm.FOUND = set()
    assert fm.add("sec-repo", str(repo), "any", "work") == 0
    assert fm.REFUSED.get("fresh") == 1, "the fixture itself must sit inside the 24 h repeat-count cooldown"
    fm.REFUSED.clear(); fm.WHY.clear()
    monkeypatch.setenv("SWARM_SWEEP_FOUND", "sec:repo")
    fm = _fill_module()
    fm.ROOT = root
    fm.UNOWNED, fm.PRIVATE, fm.HOLD, fm.LANDING = set(), [], set(), []
    fm.ONLY, fm.OWNED, fm.ROUND = None, set(), "t1"
    fm.DUE = "sec:repo"
    fm.FLOOR = True
    fm._swarm = lambda: FakeSw()
    assert fm.FOUND == {"sec:repo"}
    assert fm.add("sec-repo", str(repo), "any", "work") == 1
    assert queued == ["sec-repo-t1"], queued

# merged from test_bf_920_runnable_check_1230.py
"""rows without a runnable check get the repo's test suite instead of running dry."""
from types import SimpleNamespace as _bf920runnablecheck12_SimpleNamespace

from swarm.core import queue as _bf920runnablecheck12_queue, settings as _bf920runnablecheck12_settings


def _repos(tmp_path):
    py = tmp_path / "repo-py"; (py / "tests").mkdir(parents=True); (py / "pyproject.toml").write_text("[tool.pytest]\n")
    (py / "tests" / "test_x.py").write_text("def test_ok(): pass\n")
    js = tmp_path / "repo-js"; js.mkdir(); (js / "package.json").write_text('{"scripts": {"test": "node t.js"}}\n')
    bare = tmp_path / "repo-bare"; bare.mkdir(); (bare / "README.md").write_text("hi\n")
    return py, js, bare


def test_runnable_check_falls_back_to_the_repo_test_suite(tmp_path):
    py, js, bare = _repos(tmp_path)
    assert _bf920runnablecheck12_queue.runnable_check(str(py), "fix parser", "none") == "python3 -m pytest -q"
    assert _bf920runnablecheck12_queue.runnable_check(str(js), "fix ui", "see swarm/OPS_LOOP.log") == "npm test"
    assert _bf920runnablecheck12_queue.runnable_check(str(bare), "tidy docs", "none") == ""
    assert _bf920runnablecheck12_queue.runnable_check(str(py), "fix parser", "pytest test_x.py") == "pytest test_x.py"
    assert _bf920runnablecheck12_queue.runnable_check(str(bare), "run `go test ./...`", "") == "go test ./..."


def test_backfill_queues_rows_that_only_had_no_runnable_check(tmp_path, monkeypatch):
    monkeypatch.setitem(_bf920runnablecheck12_settings.SETTINGS, "site.asks_file", ("ASKS.md", ""))
    monkeypatch.setitem(_bf920runnablecheck12_settings.SETTINGS, "refill.enabled", (True, ""))
    py, js, bare = _repos(tmp_path)
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True)
    rows = [(str(i), f"fix item {i} in {py}/src.py", "none", f"- [ ] {i} | d | fix {i} | owner | none | x") for i in range(1, 11)]
    rows += [(str(i), f"fix item {i} in {js}/app.js", "see swarm/OPS_LOOP.log", f"- [ ] {i} | d | fix {i} | owner | none | x") for i in range(11, 16)]
    rows += [(str(i), f"tidy item {i} in {bare}/README.md", "none", f"- [ ] {i} | d | tidy {i} | owner | none | x") for i in range(16, 19)]
    added = []
    env = _bf920runnablecheck12_SimpleNamespace(
        ROOT=root, QUALITY="", DRY=False, DRAFTS=root / "drafts", WS="", LEDGER=root,
        intake=lambda: ([], 0), queued_count=lambda supply=True: 0,
        read=lambda p: "", landed_file=lambda r: r / "landed.txt",
        open_rows=lambda: iter(rows),
        bounded=lambda rid, title, check, line: _bf920runnablecheck12_queue.bounded(rid, title, check, line, env=env),
        seen=lambda base, landed, repo: any(b.startswith(base + "-") for b, _ in added),
        said_done=lambda base: None, row_work_exists=lambda repo, line: True,
        brief_text=lambda repo, rid, title, check: _bf920runnablecheck12_queue.brief_text(repo, rid, title, check, env=env),
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        draft=lambda st, vague, gated=False: "",
        model_loop=lambda st, name, body: body(),
        sw=_bf920runnablecheck12_SimpleNamespace(load=lambda: {"repos": {}}),
        git=lambda *a: "",
        repo_of=lambda text: next((str(p) for p in (py, js, bare) if str(p) in text), None),
    )
    _bf920runnablecheck12_queue.backfill({}, env=env)
    _bf920runnablecheck12_queue.backfill({}, env=env)   # the 8-per-pass cap spreads the 15 rows over two passes
    line = _bf920runnablecheck12_queue.backfill({}, env=env)
    ids = sorted(int(b.split("-")[1]) for b, _ in added)
    assert ids == list(range(1, 16)), line
    assert "skipped 3 no runnable check" in line and "15 already seen" in line, line
    by_id = {int(b.split("-")[1]): t for b, t in added}
    assert "python3 -m pytest -q" in by_id[1] and "npm test" in by_id[11]

# merged from test_fx_989_floor_tune_1230.py
"""never-empty: a tune pass whose refill rows ran out below the queue_low_wake floor sources further
real work on the same pass (supply, then standing_fill) instead of leaving the queue low until the next long tick."""
from types import SimpleNamespace as _fx989floortune1230_SimpleNamespace

import swarm.core.allocator as allocator
import swarm.ops_loop as ops_loop

RAN_OUT = "queue 4/10, running 9/30, load 2; rows 0: -; leftovers 0: -; unlanded -; skipped 6 operator, 5 over cap, 6 parked"


def test_rows_ran_out_below_the_floor_sources_further_real_work_on_the_tune_pass(tmp_path, monkeypatch):
    calls, logged = [], []
    monkeypatch.setattr(ops_loop, "refill", lambda st: RAN_OUT)

    def supply(st):
        calls.append("supply"); return "queue 4/10 below floor; queued 2: supply-repo-mod-20261230"

    def standing_fill(st):
        calls.append("standing_fill"); return "queued 1: hunt-repo-20261230"

    env = _fx989floortune1230_SimpleNamespace(
        ROOT=tmp_path, DRY=False, queue_wait_min=lambda: 0,
        jload=lambda p, d: {}, put=lambda *a: None,
        guard_duty=lambda st, duty: duty(st),
        log_line=lambda name, line: logged.append((name, line)),
        paid_guard=lambda st: "", heartbeat=lambda st: "", provider_park=lambda st: "",
        lift_holds=lambda st: "", rebalance=lambda st: "",
        refill_tune=ops_loop.refill_tune,
        queued_count=lambda: 4, supply=supply, standing_fill=standing_fill)
    allocator.tune(env=env)
    assert calls == ["supply", "standing_fill"], calls
    assert [n for n, _ in logged if n == "supply"] and [n for n, _ in logged if n == "standing_fill"], logged


def test_fill_duties_stay_off_the_tune_pass_above_the_floor(tmp_path, monkeypatch):
    calls, logged = [], []
    monkeypatch.setattr(ops_loop, "refill", lambda st: "full: queue 12/10, running 9/30, load 2")

    def supply(st):
        calls.append("supply"); return ""

    def standing_fill(st):
        calls.append("standing_fill"); return ""

    env = _fx989floortune1230_SimpleNamespace(
        ROOT=tmp_path, DRY=False, queue_wait_min=lambda: 0,
        jload=lambda p, d: {}, put=lambda *a: None,
        guard_duty=lambda st, duty: duty(st),
        log_line=lambda name, line: logged.append((name, line)),
        paid_guard=lambda st: "", heartbeat=lambda st: "", provider_park=lambda st: "",
        lift_holds=lambda st: "", rebalance=lambda st: "",
        refill_tune=ops_loop.refill_tune,
        queued_count=lambda: 12, supply=supply, standing_fill=standing_fill)
    allocator.tune(env=env)
    assert calls == [], calls
