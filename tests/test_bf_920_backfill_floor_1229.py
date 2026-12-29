"""ASKS 920: backfill is not capped at 30 briefs while the queue is below its floor with idle lanes."""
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
