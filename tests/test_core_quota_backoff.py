"""A success only lifts a quota hold when its job started after the hold (fb-2ec9c2). Run: python3 -m pytest tests/test_core_quota_backoff.py -q"""
import time

from conftest import lane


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
