"""A success only lifts a quota hold when its job started after the hold (fb-2ec9c2). Run: python3 -m pytest tests/test_core_quota_backoff.py -q"""
import time
from types import SimpleNamespace

from conftest import healthy_host, lane, mkrepo
from fixtures_retry import boot, fake_opencode, put_brief, rows_for, worker_once


def test_an_ok_from_a_job_started_before_the_quota_hold_keeps_the_backoff(swarm_stack, monkeypatch):
    st = swarm_stack({"g": lane(gateway="g", billing="free")})
    r = st.load("run")
    for d in ("paused", "backoff", "hold_causes", "conc_backoff"):
        monkeypatch.setattr(r.pools, d, {})
    monkeypatch.setattr(r._execute, "close_job", lambda *a, **k: (None, None))
    monkeypatch.setattr(r, "accept", lambda *a: None)
    monkeypatch.setattr(r.pools, "boost_failure", lambda *a: None)

    def ok(tid, start):
        f = st.root / "taken" / f"{tid}.md"
        f.write_text("x\n")
        r.pools.active["g"] = 1
        from swarm.core import worker
        worker._finish("g", {"id": tid, "file": f, "brief": "", "opts": {}}, "ok", "commits=1", "-", start)

    early = time.time() - 60
    r._execute.quota_hold("g", {"id": "q"}, "429 Too Many Requests")
    held = r.pools.paused["g"]
    ok("straggler", early)
    assert r.pools.backoff == {"g": 900} and r.pools.paused == {"g": held}
    ok("probe", time.time() + 1)
    assert r.pools.backoff == {} and r.pools.paused == {}


def test_last_attempt_rate_limit_pauses_the_lane_and_requeues(swarm_stack, fake_bin, tmp_path, monkeypatch):
    """rate_attempts exhausted on a rate limit: pause like the long wait does, requeue instead of fail rc=1."""
    stack = swarm_stack({"devin": lane(tool="devin", model="m", gateway="devin", cap=1, trailer_by_model={})}, tuning={"rate_attempts": 2})
    root, run = boot(stack, fake_bin)
    fake_bin.add("devin", 'echo "Error: Agent error: Reached free model rate limit. Upgrade to Max for higher limits. Your limit will reset in 1 minute (at 02:01 UTC)."; exit 1\n')
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s, *a: sleeps.append(s))
    task = {"id": "t-last", "cwd": str(tmp_path), "brief": "x\n", "opts": {}}
    state, _, _ = run.run("devin", task)
    assert state == "requeued", state
    assert run.pools.paused.get("devin", 0) > time.time(), run.pools.paused
    assert 70 in sleeps, sleeps


def test_a_failure_after_a_rate_limited_attempt_is_not_counted_as_rate_limit(swarm_stack, fake_bin, tmp_path, monkeypatch):
    """Only the current attempt's log tail is checked: attempt 1 rate limit, attempt 2 other fail -> lane not paused."""
    stack = swarm_stack({"devin": lane(tool="devin", model="m", gateway="devin", cap=1, trailer_by_model={})}, tuning={"rate_attempts": 2})
    root, run = boot(stack, fake_bin)
    healthy_host(monkeypatch, run)
    counter = tmp_path / "devin.calls"
    monkeypatch.setenv("COUNTER", str(counter))
    fake_bin.add("devin",
                 'n=$(cat "$COUNTER" 2>/dev/null || echo 0)\n'
                 'if [ "$n" = 0 ]; then\n'
                 '  echo 1 > "$COUNTER"\n'
                 '  echo "Error: Agent error: Reached free model rate limit. Upgrade to Max for higher limits. Your limit will reset in 1 minute (at 02:01 UTC)."\n'
                 '  exit 1\n'
                 'fi\n'
                 'echo "Error: build broke"\n'
                 'exit 1\n')
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda s, *a: sleeps.append(s))
    task = {"id": "t-after-rate", "cwd": str(tmp_path), "brief": "x\n", "opts": {}}
    state, _, _ = run.run("devin", task)
    assert 70 in sleeps, sleeps
    assert state.startswith("fail"), state
    assert not run.pools.paused.get("devin"), run.pools.paused


def test_an_outage_pauses_and_requeues_unchanged_and_neither_it_nor_a_rate_wait_counts_in_lane_rate(swarm_stack, fake_bin, tmp_path, monkeypatch):
    from swarm import cli
    stack = swarm_stack({"opencode": lane(tool="opencode", model="test/a", gateway="g", cap=1)})
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    fake_opencode(fake_bin, 'echo "Error: model_unavailable"; exit 1\n')
    put_brief(root / "queue", "t-out", repo, "Fix the bug in foo.py and commit it.")
    before = (root / "queue" / "t-out.md").read_text()
    worker_once(run, root, "opencode")
    assert (root / "queue" / "t-out.md").read_text() == before, "an outage requeues the brief unchanged"
    assert not (root / "queue" / "t-out-cont.md").exists()
    assert run.pools.paused.get("g", 0) > time.time(), run.pools.paused
    rows = rows_for(run, "t-out")
    assert any(c[3] == "outage" for c in rows), rows
    monkeypatch.setattr(cli, "_telemetry", SimpleNamespace(status_success=lambda r: True))
    assert cli.lane_rate(rows, "opencode") == (0, 0), rows
    assert cli.lane_rate(rows + [["00:00Z", "opencode", "t-last", "requeued", "rate limit", ""]], "opencode") == (0, 0)


def test_a_live_answer_does_not_lift_a_429_hold_before_it_ends(swarm_stack, monkeypatch):
    """A probe that answers (touches live/<lane>) lifts an unexpired 429/402 hold in the old code; the hold holds until it ends."""
    st = swarm_stack({"g": lane(gateway="g", billing="free")})
    r = st.load("run")
    for d in ("paused", "backoff", "hold_causes", "conc_backoff"):
        monkeypatch.setattr(r.pools, d, {})
    monkeypatch.setattr(r, "live_ok", lambda name: True)
    for cause in ("quota", "concurrency", "rate", "credit", "free-limit"):
        r.pools.paused["g"] = time.time() + 600; r.pools.hold_causes["g"] = cause
        assert r.pools.hold_active("g", time.time()), cause
        r.pools.paused["g"] = time.time() - 1
        assert not r.pools.hold_active("g", time.time()), cause


def test_a_provider_outage_hold_still_yields_to_a_live_answer(swarm_stack, monkeypatch):
    st = swarm_stack({"g": lane(gateway="g", billing="free")})
    r = st.load("run")
    for d in ("paused", "backoff", "hold_causes", "conc_backoff"):
        monkeypatch.setattr(r.pools, d, {})
    monkeypatch.setattr(r, "live_ok", lambda name: True)
    r.pools.paused["g"] = time.time() + 600; r.pools.hold_causes["g"] = "outage"
    assert not r.pools.hold_active("g", time.time())


def test_a_repeated_429_with_a_short_reset_grows_the_hold_backoff(swarm_stack, monkeypatch):
    """A 429 whose named reset is about a minute away must not retry in a minute: each 429 again doubles the floor."""
    st = swarm_stack({"g": lane(gateway="g", reset="daily")})
    r = st.load("run")
    for d in ("paused", "backoff", "hold_causes", "held_at"):
        monkeypatch.setattr(r.pools, d, {})
    qline = "status 429 rate limit exceeded, resets in 1 minute"
    r._execute.quota_hold("g", {"id": "q"}, qline)
    first = r.pools.paused["g"] - time.time()
    assert first >= 900 - 5, first
    r.pools.paused["g"] = 0
    r._execute.quota_hold("g", {"id": "q"}, qline)
    second = r.pools.paused["g"] - time.time()
    assert second >= 1800 - 5, second
