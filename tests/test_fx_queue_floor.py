"""Queue floor: below ~2 h of work with an idle lane (free/public included), retake passed modules sooner, then let backed-off sweeps run, and log why when neither reaches the floor."""
import importlib.util, os, subprocess, time, types

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _git(cwd, *a, env=None):
    e = dict(os.environ, **(env or {}))
    r = subprocess.run(["git", "-C", str(cwd), *a], capture_output=True, text=True, env=e)
    return r.stdout if r.returncode == 0 else None


def _mkrepo(tmp_path, files=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    for name, text in (files or {"a.py": "x" * 3000, "b.py": "y" * 3000, "c.py": "z" * 3000}).items():
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    return repo


def _fake_env(repo):
    def git(r, *a): return _git(r, *a) or ""
    def gq(r, *a): return _git(r, *a)
    return types.SimpleNamespace(
        ROOT=None, tidy_base=lambda r: "main", git=git, gq=gq,
        vendored=lambda r, b, ps: set(), marked=lambda r, b, p: False,
        read=lambda p: "", landed_file=lambda root: root / "LANDED.txt",
        sw=types.SimpleNamespace(covers=lambda n, x: False, _files_named=lambda t: set()),
    )


def _fill_module():
    spec = importlib.util.spec_from_file_location("fillmod_queue_floor", os.path.join(REPO, "src/swarm/fill.py"))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def _replay_env(tmp_path, repo, now, run=None):
    from swarm.core import queue as Q
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "queue" / "hunt-other-20260101.md").write_text("cwd: /other\nlane: any\nwork\n")
    done = root / "done" / "supply-old-1.md"
    done.write_text(f"cwd: {repo}\npaths: a.py\n")
    t = now - 12 * 3600
    os.utime(done, (t, t))
    R = {"schedule": {"total": 4}, "fill": {"surge_max": 3}, "tick": {"refill_below": 120},
         "lanes": {"free": {"billing": "free", "cap": 2, "privacy": "any"}},
         "repos": {"workspace": str(tmp_path) + "/", "public": ["repo"], "private": ["retired"], "unowned": ["retired"]},
         "landing": {"auto": [str(repo)]},
         "site": {"owners": {"desk": ["repo"]}, "supply_words": [], "supply_only": {}}}
    env = _fake_env(repo)
    env.ROOT = root
    env.DRY = False
    env.sw.status_rows = lambda h: []
    env.sw._repo_key = lambda cwd: os.path.realpath(cwd)
    env.sw.load = lambda: R
    env.sw.drain_rate = lambda h, root: 2.0
    env.sw.offpeak_backlog = lambda R, h, now: False
    env.sw.fill_bucket = lambda now: "r1"
    env.pool_held = lambda R, lane, rows, now: False
    env.routing = types.SimpleNamespace(lane_quota=lambda R, lane, root, now: {"held": False, "windows": []})
    env.queued_count = lambda supply=True: sum(1 for f in (root / "queue").glob("*.md") if supply or not f.name.startswith("supply-"))
    env.jload = lambda p, d: d
    env.tool = lambda name, r: name
    env.loop_due = Q.loop_due
    env.sweep_parts = Q.sweep_parts
    env.sweep_repos = Q.sweep_repos
    env._queued = []
    env._sweep_pending = lambda st, key, tid, now: Q._sweep_pending(st, key, tid, now, env=env)
    if run is not None: env.run = run
    fm = _fill_module()
    fm.CONF = {**R, "lanes": {}, "kinds": {}}
    fm.LANDING = fm.landing()
    fm.UNOWNED, fm.PRIVATE, fm.HOLD = {"retired"}, {"retired"}, set()
    env.fillmod = lambda: fm
    from swarm.core import supply as QS
    env.supply_lanes = lambda R, now: QS.supply_lanes(R, now, env=env)
    env.supply_repo = lambda repo, *a, **k: QS.supply_repo(repo, *a, env=env, **k)
    env.add_brief = lambda tid, text: True
    return env, root, R, fm


def test_queue_floor_retakes_passed_module_sooner(tmp_path):
    from swarm.core import supply as Q
    repo = _mkrepo(tmp_path, {"a.py": "x" * 3000, "tiny.py": "x" * 300})
    now = time.time()
    env = _fake_env(repo)
    passes = {"supply-a-20260101": (now - 12 * 3600, False, "a.py")}
    default, _ = Q.supply_repo(str(repo), [], passes, [], now, env=env)
    assert "a.py" not in list(default), "default 3-day pass memory holds a.py"
    floor, _ = Q.supply_repo(str(repo), [], passes, [], now, floor=True, env=env)
    assert "a.py" in list(floor), "below the floor a 6 h old pass is retaken"
    assert "tiny.py" not in list(floor)


def test_overnight_replay_retakes_then_runs_backed_off_sweeps_to_the_floor(tmp_path):
    from swarm.core import supply as QS, queue as Q
    now = time.time()
    repo = _mkrepo(tmp_path, {"a.py": "x" * 3000})
    _git(repo, "checkout", "-q", "-b", "lane/new", "main")
    (repo / "a.py").write_text("y" * 3000)
    _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "recent touch")
    _git(repo, "checkout", "-q", "main")
    run_calls = []
    def run(*argv, env=None):
        run_calls.append(env.get("SWARM_SWEEP_DUE", ""))
        for i in range(4):
            (root / "queue" / f"hunt-repo-2026010{i + 1}.md").write_text("cwd: /w/repo\nlane: any\nwork\n")
        return 0, "queued 4"
    env, root, R, fm = _replay_env(tmp_path, repo, now, run=run)
    out_supply = QS.supply({}, now, env=env)
    assert "below floor" in out_supply and ("branch=" in out_supply or "taken=" in out_supply), out_supply
    st = {}
    for k in ("hunt", "sec"):
        st.setdefault("loops", {})[Q.sweep_key(k, "repo")] = {"step": 7, "last": now - 10, "outcome": "empty"}
    env.queued_count = lambda supply=True: sum(1 for f in (root / "queue").glob("*.md") if supply or not f.name.startswith("supply-"))
    out = Q.standing_fill(st, env=env)
    assert out.startswith("queued 4"), out
    assert run_calls and "hunt:repo" in run_calls[0], run_calls
    assert env.queued_count() == 5, list((root / "queue").glob("*.md"))
    assert not any("retired" in f.stem for f in (root / "queue").glob("*.md"))


def test_standing_fill_marks_find_loops_so_fill_does_not_hold_their_repeat(tmp_path):
    from swarm.core import queue as Q
    now = time.time()
    repo = _mkrepo(tmp_path, {"a.py": "x" * 3000})
    calls = []
    def run(*argv, env=None):
        calls.append(env)
        return 0, "queued 0; gates refused: fresh=1"
    env, root, R, fm = _replay_env(tmp_path, repo, now, run=run)
    st = {"loops": {
        Q.sweep_key("hunt", "repo"): {"step": 7, "last": now - 10, "outcome": "find"},
        Q.sweep_key("sec", "repo"): {"step": 7, "last": now - 10, "outcome": "empty"},
    }}
    out = Q.standing_fill(st, env=env)
    assert calls, out
    found = set((calls[0].get("SWARM_SWEEP_FOUND") or "").split(","))
    assert "hunt:repo" in found, found
    assert "sec:repo" not in found, found


def test_overnight_replay_logs_why_the_floor_cannot_be_reached(tmp_path):
    from swarm.core import supply as QS, queue as Q
    now = time.time()
    repo = _mkrepo(tmp_path, {"a.py": "x" * 3000})
    def run(*argv, env=None):
        return 0, "queued 0; gates refused: fresh=1\nrefused hunt-repo: fresh"
    env, root, R, fm = _replay_env(tmp_path, repo, now, run=run)
    fm.LANDING = []   # supply has no candidate repo to scan
    out_supply = QS.supply({}, now, env=env)
    assert "below floor" in out_supply, out_supply
    st = {}
    for k in ("hunt", "sec"):
        st.setdefault("loops", {})[Q.sweep_key(k, "repo")] = {"step": 7, "last": now - 10, "outcome": "empty"}
    out = Q.standing_fill(st, env=env)
    assert "below floor 5" in out and "fresh=1" in out, out


def test_supply_lanes_includes_idle_free_and_public_lanes(tmp_path):
    from swarm.core import supply as Q
    (tmp_path / "taken").mkdir(); (tmp_path / "taken" / "running.md").write_text("lane: any\n")
    R = {"lanes": {
        "paid_under": {"billing": "plan", "cap": 2},
        "free": {"billing": "free", "cap": 2, "privacy": "any"},
        "public": {"billing": "free", "cap": 1, "privacy": "public"},
        "full": {"billing": "free", "cap": 1},
        "held": {"billing": "free", "cap": 2},
        "spent": {"billing": "free", "cap": 2},
        "off": {"billing": "free", "cap": 0},
    }}
    quotas = {
        "paid_under": {"held": False, "windows": [{"kind": "monthly", "used_pct": 20.0}]},
        "free": {"held": False, "windows": []},
        "public": {"held": False, "windows": [{"kind": "daily", "used_pct": 10.0}]},
        "full": {"held": False, "windows": []},
        "held": {"held": False, "windows": []},
        "spent": {"held": False, "windows": [{"kind": "daily", "used_pct": 99.0}]},
        "off": {"held": False, "windows": []},
    }
    rows = [["00:00Z", "full", "running", "start"]]
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        sw=types.SimpleNamespace(status_rows=lambda h: rows),
        pool_held=lambda cfg, ln, rs, now: ln == "held",
        routing=types.SimpleNamespace(lane_quota=lambda cfg, ln, root, now: quotas[ln]),
    )
    assert Q.supply_lanes(R, now=1_700_000_000.0, env=env) == ["paid_under", "free", "public"]


def test_idle_floor_fills_to_sixty_in_one_tick(tmp_path):
    from swarm.core import supply
    now = time.time()
    repo = _mkrepo(tmp_path, {"a.py": "x" * 3000})
    env, root, config, fm = _replay_env(tmp_path, repo, now)
    config["schedule"]["total"] = 30
    env.sw.drain_rate = lambda *_: 140
    fm.supply_repos = lambda key: {f"/repo{i}" for i in range(12)}
    env.supply_repo = lambda *a, **kw: ([f"mod{i}.py" for i in range(6)], 6)
    ids = set()
    env.add_brief = lambda tid, text: ids.add(tid) or True
    supply.supply({}, now, env=env)
    assert len(ids) + env.queued_count() == 60
    config["fill"]["surge_max"] = 0
    ids.clear()
    assert supply.supply({}, now, env=env) == "" and not ids, "off unless fill.surge_max is set"


def test_floor_fills_past_repo_open_limit_without_retaking_live_path(tmp_path):
    from swarm.core import supply as QS
    now = time.time()
    files = {f"m{i}.py": "x" * 3000 for i in range(10)}
    repo = _mkrepo(tmp_path, files)
    env, root, R, fm = _replay_env(tmp_path, repo, now)
    R["schedule"]["total"] = 10
    live = root / "taken" / "supply-live-20260101.md"
    live.write_text(f"cwd: {repo}\npaths: m0.py\n")
    added = []
    env.add_brief = lambda tid, text: added.append(text) is None
    out = QS.supply({}, now, env=env)
    assert len(added) == 9, (out, len(added))
    assert not any("paths: m0.py" in t for t in added), out


def test_supply_retake_gets_a_new_id_when_the_same_day_pass_id_is_held(tmp_path):
    from swarm.core import supply as QS
    now = time.time()
    repo = _mkrepo(tmp_path, {"a.py": "x" * 3000})
    env, root, R, fm = _replay_env(tmp_path, repo, now)
    day = time.strftime("%Y%m%d", time.gmtime(now))
    held = root / "done" / f"supply-repo-a-py-{day}.md"
    held.write_text(f"cwd: {repo}\npaths: a.py\n")
    t = now - 12 * 3600
    os.utime(held, (t, t))
    added = []
    env.add_brief = lambda tid, text: (added.append(tid) or True)
    out = QS.supply({}, now, env=env)
    assert added == [f"supply-repo-a-py-{day}-r1"], out
