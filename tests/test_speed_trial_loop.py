"""The ASKS 1252 speed-trial loop: owned projects rotate, its schedule starts daily, small gains back off and real finds reset."""
import types

from swarm.addons import operator as op
from swarm.core import queue as Q


def _speed_env(tmp_path, queued):
    ws = tmp_path / "workspace"
    for name in ("alpha", "beta", "gamma"):
        (ws / name).mkdir(parents=True)
    conf = {"site": {"owners": {"owner-a": ["beta", "alpha"], "owner-b": ["alpha", "missing"]}},
            "repos": {"workspace": str(ws)}}

    def add_brief(name, text):
        queued[name] = text
        return True

    return types.SimpleNamespace(ROOT=tmp_path, WS=ws, sw=types.SimpleNamespace(load=lambda: conf),
                                 QUALITY="QUALITY\n", add_brief=add_brief)


def test_speed_trials_rotate_owned_projects_and_carry_the_method(tmp_path):
    queued = {}
    env = _speed_env(tmp_path, queued)
    st = {}

    first = op._speed_trial(st, env=env)
    (name, text), = queued.items()
    assert first.startswith(f"queued {name}")
    assert name.startswith("speed-alpha-") and text.startswith(f"cwd: {tmp_path / 'workspace' / 'alpha'}\nlane: any\n")
    assert "Target a 100x speedup and 99.9% reductions" in text
    assert "gain of at least 5%" in text and "SPEED_TRIAL: empty pct=<best>" in text and "SPEED_TRIAL: find pct=<measured>" in text and "positive percent improvement" in text

    queued.clear()
    second = op._speed_trial(st, env=env)
    (name, text), = queued.items()
    assert second.startswith(f"queued {name}")
    assert name.startswith("speed-beta-") and "speed-gamma-" not in name


def test_the_speed_loop_backs_off_from_daily_and_a_find_resets_to_daily():
    st, key, t0 = {}, "model:speed_trial", 1_700_000_000.0
    start = Q.LOOP_STEPS_H.index(24)

    assert Q.loop_due(st, key, "empty", now=t0, start_step=start) == t0 + 48 * 3600
    assert st["loops"][key]["step"] == start + 1
    assert Q.loop_due(st, key, "empty", now=t0 + 60, start_step=start) == t0 + 60 + 96 * 3600
    assert Q.loop_due(st, key, "find", now=t0 + 120, detail="speed-alpha", start_step=start) == t0 + 120 + 24 * 3600
    assert st["loops"][key]["step"] == start

    assert Q.loop_due({}, "model:self_improve", "find", now=t0) == t0 + 3 * 3600   # existing loops keep the 3 h floor


def test_a_reported_gain_under_five_percent_is_empty_and_a_real_gain_stays_a_find(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    patch = out / "speed-alpha-01010101.patch"
    env = types.SimpleNamespace(ROOT=tmp_path, loop_outcome=lambda st, ids, now=None: ("find", "speed-alpha-01010101"))

    patch.write_text("diff --git a/REPORT-speed b/REPORT-speed\n+SPEED_TRIAL: empty pct=4.9\n")
    assert op._speed_outcome({}, ["speed-alpha-01010101"], env=env) == ("empty", "speed-alpha-01010101")

    patch.write_text("diff --git a/REPORT-speed b/REPORT-speed\n+SPEED_TRIAL: empty pct=4.9\n+SPEED_TRIAL: find pct=8.8\n")
    assert op._speed_outcome({}, ["speed-alpha-01010101"], env=env) == ("find", "speed-alpha-01010101")


def test_speed_trial_is_an_operator_duty_and_uses_the_daily_model_loop(configure):
    from swarm import ops_loop
    configure({"ops.addons": ["operator"], "ops.duties_off": []})
    assert "speed_trial" in {d.__name__ for d in ops_loop.duties()}

    called = {}
    def model_loop(st, name, body, now=None, **kw):
        called.update(name=name, kw=kw)
        return body()

    env = types.SimpleNamespace(LOOP_STEPS_H=Q.LOOP_STEPS_H, model_loop=model_loop)
    env._speed_trial = lambda st: "body ran"
    env._speed_outcome = lambda st, ids, now=None: (None, None)
    assert op.speed_trial({}, env=env) == "body ran"
    assert called["name"] == "speed_trial"
    assert called["kw"]["start_step"] == Q.LOOP_STEPS_H.index(24)
    assert called["kw"]["outcome_fn"] is env._speed_outcome


def test_the_model_loop_marks_under_five_empty_and_a_real_gain_a_find(tmp_path):
    for d in ("queue", "taken", "out"):
        (tmp_path / d).mkdir(exist_ok=True)
    bid = "speed-alpha-01010101"
    patch = tmp_path / "out" / f"{bid}.patch"
    t0 = 1_700_000_000.0
    start = Q.LOOP_STEPS_H.index(24)
    calls = []

    def generic_outcome(st, ids, now=None):
        return (None, None) if not ids else ("find", ids[0])

    env = types.SimpleNamespace(ROOT=tmp_path, _queued=[], log_line=lambda *a: None,
                                loop_key=Q.loop_key, loop_due=Q.loop_due, loop_outcome=generic_outcome)
    speed_env = types.SimpleNamespace(ROOT=tmp_path, loop_outcome=generic_outcome)
    outcome_fn = lambda st, ids, now=None: op._speed_outcome(st, ids, now, env=speed_env)

    def body():
        calls.append(bid)
        env._queued.append(bid)
        return f"queued {bid}"

    st = {}
    assert Q.model_loop(st, "speed_trial", body, now=t0, env=env, start_step=start, outcome_fn=outcome_fn) == f"queued {bid}"
    assert st["model_loops"]["speed_trial"]["pending"] == [bid]

    patch.write_text("+SPEED_TRIAL: empty pct=4.9\n")
    assert Q.model_loop(st, "speed_trial", body, now=t0 + 60, env=env, start_step=start, outcome_fn=outcome_fn) is None
    assert len(calls) == 1
    assert st["loops"]["model:speed_trial"]["step"] == start + 1
    assert st["loops"]["model:speed_trial"]["interval_h"] == 48

    patch.write_text("+SPEED_TRIAL: find pct=8.8\n")
    st = {"model_loops": {"speed_trial": {"pending": [bid]}}}
    assert Q.model_loop(st, "speed_trial", body, now=t0 + 120, env=env, start_step=start, outcome_fn=outcome_fn) is None
    assert st["loops"]["model:speed_trial"]["step"] == start
    assert st["loops"]["model:speed_trial"]["interval_h"] == 24


def test_speed_trials_never_pick_an_unowned_repo(tmp_path):
    ws = tmp_path / "workspace"
    for name in ("alpha", "beta", "gamma"):
        (ws / name).mkdir(parents=True)
    conf = {"site": {"owners": {"owner-a": ["alpha", "beta"], "owner-b": ["gamma"]}},
            "repos": {"workspace": str(ws), "unowned": ["alpha"]}}
    queued = {}
    env = types.SimpleNamespace(ROOT=tmp_path, WS=ws, sw=types.SimpleNamespace(load=lambda: conf), QUALITY="",
                                add_brief=lambda name, text: queued.setdefault(name, text) and True)
    st = {}
    assert op._speed_trial(st, env=env).startswith("queued speed-beta-")
    queued.clear()
    assert op._speed_trial(st, env=env).startswith("queued speed-gamma-")
    assert not any("speed-alpha-" in k for k in queued)


def test_a_live_speed_brief_prevents_duplicate_queued_trials(tmp_path):
    ws = tmp_path / "workspace"
    (ws / "alpha").mkdir(parents=True)
    (tmp_path / "queue").mkdir()
    (tmp_path / "queue" / "speed-alpha-01010100.md").write_text("cwd: /tmp/x\n")
    conf = {"site": {"owners": {"owner-a": ["alpha"]}}, "repos": {"workspace": str(ws)}}
    adds = []
    env = types.SimpleNamespace(ROOT=tmp_path, WS=ws, sw=types.SimpleNamespace(load=lambda: conf), QUALITY="",
                                add_brief=lambda name, text: adds.append(name) or True)
    assert op._speed_trial({}, env=env) == "speed trial already queued"
    assert not adds


def test_model_loop_does_not_queue_a_second_speed_trial_while_the_first_is_pending(tmp_path):
    for d in ("queue", "taken", "out"):
        (tmp_path / d).mkdir(exist_ok=True)
    start = Q.LOOP_STEPS_H.index(24)
    calls = []
    def outcome(st, ids, now=None):
        return ("pending", None) if ids else (None, None)
    env = types.SimpleNamespace(ROOT=tmp_path, _queued=[], log_line=lambda *a: None,
                                loop_key=Q.loop_key, loop_due=Q.loop_due, loop_outcome=outcome)
    def body():
        calls.append(1)
        env._queued.append("speed-alpha-01010100")
        return "queued speed-alpha-01010100"
    st = {}
    assert Q.model_loop(st, "speed_trial", body, now=1_700_000_000.0, env=env, start_step=start, outcome_fn=outcome) == "queued speed-alpha-01010100"
    assert Q.model_loop(st, "speed_trial", body, now=1_700_000_060.0, env=env, start_step=start, outcome_fn=outcome) is None
    assert len(calls) == 1


def test_speed_trial_id_fits_the_id_pattern_for_a_long_repo_name(tmp_path):
    from swarm import cli as sw
    ws = tmp_path / "workspace"
    name = "Long-Repo-" + "x" * 80
    (ws / name).mkdir(parents=True)
    conf = {"site": {"owners": {"owner-a": [name]}}, "repos": {"workspace": str(ws)}}
    queued = {}
    env = types.SimpleNamespace(ROOT=tmp_path, WS=ws, sw=types.SimpleNamespace(load=lambda: conf), QUALITY="",
                                add_brief=lambda n, t: queued.setdefault(n, t) and True)
    op._speed_trial({}, env=env)
    bid, = queued
    assert not sw.id_err(bid) and bid.startswith("speed-long-repo-"), bid


def test_a_dropped_report_only_branch_whose_fix_landed_on_main_counts_as_a_find(tmp_path):
    import os, pathlib, subprocess
    env_git = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env_git).stdout.strip()

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("slow\n"); git(repo, "add", "app.py"); git(repo, "commit", "-qm", "base")
    bid = "speed-alpha-01010749"
    git(repo, "checkout", "-q", "-b", f"lane/{bid}-swarm")
    (repo / "app.py").write_text("fast\n"); git(repo, "add", "app.py"); git(repo, "commit", "-qm", "speed fix")
    fix = git(repo, "rev-parse", "HEAD")
    (repo / f"REPORT-{bid}.md").write_text("SPEED_TRIAL: find pct=72.3\n")
    git(repo, "add", f"REPORT-{bid}.md"); git(repo, "commit", "-qm", "report")
    git(repo, "checkout", "-q", "main")

    for d in ("out", "done"):
        (tmp_path / d).mkdir(exist_ok=True)
    (tmp_path / "out" / f"{bid}.patch").write_text("diff --git a/REPORT x b/REPORT x\n+SPEED_TRIAL: find pct=72.3\n")
    (tmp_path / "done" / f"{bid}.md").write_text(f"cwd: {repo}\nlane: any\n")
    (tmp_path / "landed.txt").write_text("")
    rows = [["01-02 04:00Z", "omp", bid, "dropped", "report-only (report files are never merged)"]]
    env = types.SimpleNamespace(
        ROOT=tmp_path, loop_outcome=lambda st, ids, now=None: Q.loop_outcome(st, ids, now, env=env),
        sw=types.SimpleNamespace(status_rows=lambda h: rows), read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        landed_file=lambda r: pathlib.Path(r) / "landed.txt")
    assert op._speed_outcome({}, [bid], env=env) == ("empty", None)   # a dropped branch whose fix is not on main is not a find
    git(repo, "cherry-pick", fix)   # the owner PR landed the non-report fix; the branch keeps only its report commit
    assert op._speed_outcome({}, [bid], env=env) == ("find", bid)

    key, t0 = "model:speed_trial", 1_700_000_000.0
    start = Q.LOOP_STEPS_H.index(24)
    st = {}
    assert Q.loop_due(st, key, "empty", now=t0, start_step=start) == t0 + 48 * 3600
    assert Q.loop_due(st, key, "find", now=t0 + 60, detail=bid, start_step=start) == t0 + 60 + 24 * 3600
