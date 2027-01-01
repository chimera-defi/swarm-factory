"""Claiming shares the quota reading and a brief's classification across lanes, so start_lock is not held
for repeated db/file work. Hermetic: temp root, routing and repo; no live state.

Run: uv run --frozen python -m pytest tests/test_claim_lock_budget.py -q
"""
import json
import os
import sqlite3
import time

from conftest import lane, mkrepo


def _setup(swarm_stack, tmp_path, nlanes=4, nbriefs=5):
    lanes = {f"l{i}": lane(model=f"m{i}/x", gateway=f"g{i}", cap=2, pool="p", plan_usd=10,
                           budget_jobs=100, reset="daily", keep_pins="wait") for i in range(nlanes)}
    lanes["locked"] = lane(model="lk/x", gateway="lk", cap=1, keep_pins="wait")
    st = swarm_stack(lanes)
    run = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    for i in range(nbriefs):
        f = st.root / "queue" / f"b{i:02d}.md"
        f.write_text(f"cwd: {repo}\nlane: locked\nDo the thing and run its test.\n")
        old = time.time() - 300 - i
        os.utime(f, (old, old))
    run.pools.active = {k: 0 for k in lanes}
    run.pools.active["locked"] = 1
    for i in range(min(3, nlanes)): run.pools.active[f"l{i}"] = 1
    run.pools.paused, run.pools.backoff, run.pools.gated, run.pools.look_after, run.pools.lane_stops = {}, {}, {}, {}, {}
    run.pools.METER, run.cooling, run.start_due = {}, {}, {}
    run.SPACING = 0
    return st, run, st.root


def _claim(run, i):
    run.pools.look_after = {}; run.start_due = {}
    run._claim(f"l{i}", f"g{i}")


def test_n_lane_claims_share_one_quota_read_per_window(swarm_stack, tmp_path, monkeypatch):
    st, run, root = _setup(swarm_stack, tmp_path)
    con = sqlite3.connect(root / "telemetry.db")
    con.execute("CREATE TABLE meter (ts TEXT, lane TEXT, window TEXT, used_frac REAL)")
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    con.executemany("INSERT INTO meter VALUES (?,?,?,?)",
                    [(iso, f"l{i}", "5h", 0.5) for i in range(4) for _ in range(50)])
    con.commit(); con.close()
    from swarm.adapters import probe
    probe._QUOTA_CACHE.clear()
    getattr(run.pools, "_quota_rows", {}).clear()
    calls, orig = [], probe.quota_readings

    def counting(*a, **k):
        calls.append(1)
        return orig(*a, **k)

    monkeypatch.setattr(probe, "quota_readings", counting)
    for i in range(4):
        with open(root / "telemetry.db", "ab") as fh: fh.write(b"")   # every write moves db/wal mtimes
        os.utime(root / "telemetry.db", None)
        _claim(run, i)
    assert len(calls) == 1, f"four lane claims in one 10 s window read the quota db {len(calls)} times"


def test_pass_memos_see_a_mid_pass_host_change(swarm_stack, tmp_path, monkeypatch):
    """Review rv2: the pass memo key dropped live host inputs (host_hold/host_full/draining/devin_ok, box guards),
    so a host change mid-pass served the old slot_cap/pool_yield answer (grid: slot 5 vs fresh 2, yield False vs
    fresh True) and let starts through that old code stopped. The host-dependent answers are re-checked per ask."""
    lanes = {f"l{i}": lane(model=f"m{i}/x", gateway=f"g{i}", cap=2, pool="p",
                           budget_jobs=100, reset="daily") for i in range(4)}
    st = swarm_stack(lanes)
    run = st.load("run")
    run.pools.R["bounds"] = {k: [0, 5] for k in lanes}
    run.pools.active = {k: 0 for k in lanes}; run.pools.active["l1"] = 2
    run.pools.paused, run.pools.backoff, run.pools.gated, run.pools.look_after, run.pools.lane_stops = {}, {}, {}, {}, {}
    held = [True]   # peers held at first: l1 borrows their slots; then the hold lifts and they reclaim them
    monkeypatch.setattr(run, "host_hold", lambda ln: held[0])
    monkeypatch.setattr(run._offload, "host_hold", lambda ln: held[0])
    with run.pools.claim_pass():
        assert run.pools.slot_cap("l1") == 5
        assert run.pools.pool_yield("l1") == run.pools._pool_yield("l1")
        held[0] = False
        assert run.pools.slot_cap("l1") == run.pools._slot_cap("l1") == 2, "mid-pass host_hold change served the old slot cap"
        assert run.pools.pool_yield("l1") == run.pools._pool_yield("l1") is True, "mid-pass host_hold change served the old yield answer"
        run.pools.active["l1"] = 1
        assert run.pools.slot_cap("l1") == run.pools._slot_cap("l1")
        assert run.pools.pool_yield("l1") == run.pools._pool_yield("l1")


def test_claim_pass_shares_the_delivery_scan_across_lanes(swarm_stack, tmp_path, monkeypatch):
    """lane_brief_mine's delivery_first scan (every lane: public_brief, host_only, connected, lane_refuses_brief)
    runs once per brief per take() pass, not per lane/loop/ask: a delivering hamster lane keeps lane:any briefs
    queued while each pool lane looks, and connected() is asked once per brief per claim."""
    from conftest import healthy_host
    import swarm.boxes.offload as offload_mod
    from swarm.core import tools
    nlanes, nbriefs = 4, 5
    lanes = {f"l{i}": lane(model=f"m{i}/x", gateway=f"g{i}", cap=2, pool="p", plan_usd=10,
                           budget_jobs=100, reset="daily", wait_s=100000) for i in range(nlanes)}
    lanes["zham"] = lane(tool="hamster", model="h/x", gateway="gh", cap=1, sandbox=True, wait_s=100000)
    st = swarm_stack(lanes, repos={"public": [str(tmp_path)]})
    run = st.load("run")
    healthy_host(monkeypatch, offload_mod, run)
    repo = mkrepo(tmp_path / "repo")
    for i in range(nbriefs):
        f = st.root / "queue" / f"b{i:02d}.md"
        f.write_text(f"cwd: {repo}\nlane: any\nDo the thing number {i} and run its test for a while.\n")
        old = time.time() - 300 - i
        os.utime(f, (old, old))
    run.pools.active = {k: 0 for k in lanes}
    run.pools.paused, run.pools.backoff, run.pools.gated, run.pools.look_after, run.pools.lane_stops = {}, {}, {}, {}, {}
    run.pools.METER, run.cooling, run.start_due = {}, {}, {}
    run.SPACING = 0
    calls = []
    monkeypatch.setattr(tools.of({"tool": "hamster"}), "connected",
                        lambda cwd: calls.append(cwd) or ("o/r", "https://x/r.git"))
    for i in range(nlanes):
        _claim(run, i)
    assert len(calls) <= 2 * nbriefs * nlanes, f"four claims asked connected() {len(calls)} times for {nbriefs} briefs"


def test_quota_ttl_still_applies_a_fresh_db_stop_within_10s(tmp_path):
    from swarm.adapters import probe
    from swarm.core import quota as Q
    cfg = {"lanes": {"x": {"model": "x/m", "gateway": "gx", "windows": [{"kind": "5h", "resets": "rolling"}]}}}
    probe.configure(quota=Q, load=lambda: cfg, lane_held=lambda *a, **k: False, providers=None, db="telemetry.db")
    probe._QUOTA_CACHE.clear()
    now = 1_700_000_000.0
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE meter (ts TEXT, lane TEXT, window TEXT, used_frac REAL)")
    con.execute("INSERT INTO meter VALUES (?,?,?,?)", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "x", "5h", 0.2))
    con.commit(); con.close()
    pct = lambda t: probe.quota_readings(tmp_path, cfg, t)["x"]["binding"][1]
    assert pct(now) == 20.0
    con = sqlite3.connect(db)
    con.execute("INSERT INTO meter VALUES (?,?,?,?)", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 1)), "x", "5h", 1.0))
    con.commit(); con.close()
    os.utime(db, None)
    assert pct(now + 10) >= 99.0, "a fresh telemetry reading must apply once the 10 s quota window ends"


def test_same_brief_is_classed_once_across_lanes(swarm_stack, tmp_path, monkeypatch):
    st, run, root = _setup(swarm_stack, tmp_path, nlanes=4, nbriefs=5)
    from swarm.core import brief as B
    getattr(B, "_FINDINGS_CACHE", {}).clear(); B._BRIEF_CACHE.clear()
    calls, orig = [], B.findings

    def counting(*a, **k):
        calls.append(1)
        return orig(*a, **k)

    monkeypatch.setattr(B, "findings", counting)
    for i in range(4):
        _claim(run, i)
    assert len(calls) == 5, f"five briefs over four lanes were classed {len(calls)} times"


def test_repo_origin_changed_to_denied_is_never_answered_from_a_cached_allow(tmp_path, monkeypatch):
    """Regression: the SSH repo check cached (path, deny list) without the origin url, so a repo whose origin remote
    changed to a denied value kept its cached allow for up to ALLOWED_TTL. Keying on the current origin re-reads it."""
    import subprocess as sp
    import swarm.boxes.ssh as ssh
    deny = ("denied.example",)
    real_cfg = ssh.cfg
    monkeypatch.setattr(ssh, "cfg", lambda k: deny if k == "deny" else real_cfg(k))
    repo = mkrepo(tmp_path / "repo")
    def git(*a):
        sp.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    git("remote", "add", "origin", "https://safe.example/r.git")
    ssh._ALLOWED.clear()
    assert ssh.allowed(repo) is True
    git("remote", "set-url", "origin", "https://denied.example/r.git")
    assert ssh.allowed(repo) is False, "a repo whose origin became denied must not keep its cached allow"


def test_quota_row_updated_10_25s_ago_is_not_served_old(swarm_stack, tmp_path):
    """Regression: the combined quota cache re-stamped a bucket with the reading cached before the row moved, so a pick
    10.25 s after the meter row was updated still decided on the old reading. A reused row is never older than 10 s."""
    import sqlite3
    import time as _time
    from conftest import lane as _lane
    lanes = {"l0": _lane(model="m0/x", gateway="g0", cap=2, pool="p", plan_usd=10,
                         budget_jobs=100, reset="daily", keep_pins="wait")}
    st = swarm_stack(lanes)
    run = st.load("run")
    root = st.root
    con = sqlite3.connect(root / "telemetry.db")
    con.execute("CREATE TABLE meter (ts TEXT, lane TEXT, window TEXT, used_frac REAL)")
    t0 = 1_700_000_000.0
    iso = lambda t: _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(t))
    con.execute("INSERT INTO meter VALUES (?,?,?,?)", (iso(t0 - 60), "l0", "5h", 0.5))
    con.commit(); con.close()
    from swarm.adapters import probe
    probe._QUOTA_CACHE.clear()
    getattr(run.pools, "_quota_rows", {}).clear()
    run.pools._quota_row("l0", t0 + 2)
    con = sqlite3.connect(root / "telemetry.db")
    con.execute("INSERT INTO meter VALUES (?,?,?,?)", (iso(t0 - 59), "l0", "5h", 1.0))
    con.commit(); con.close()
    os.utime(root / "telemetry.db", None)
    u = t0 + 2.05
    run.pools._quota_row("l0", u + 8)
    q = run.pools._quota_row("l0", u + 10.25)
    assert q is not None and q.get("used") == 1.0, f"old reading served 10.25 s after the row update: {q and q.get('used')}"


def test_pass_memos_key_now_a_mid_pass_stop_is_not_let_through(swarm_stack, tmp_path):
    """Review rv2: the pass memos keyed per lane without `now`, so the first ask's answer served the whole pass and a
    stop appearing mid-pass was let through where the old per-ask check stopped it. Keying by now re-asks per now."""
    lanes = {f"l{i}": lane(model=f"m{i}/x", gateway=f"g{i}", cap=2, pool="p",
                           budget_jobs=100, reset="daily") for i in range(4)}
    st = swarm_stack(lanes)
    run = st.load("run")
    run.pools.R["bounds"] = {k: [0, 5] for k in lanes}
    run.pools.active = {k: 2 for k in lanes}
    run.pools.paused, run.pools.backoff, run.pools.gated, run.pools.look_after, run.pools.lane_stops = {}, {}, {}, {}, {}
    t0 = time.time()
    with run.pools.claim_pass():
        for now, mutate in [(t0, None), (t0 + 1, lambda: run.pools.look_after.__setitem__("l0", t0 + 50)),
                            (t0 + 2, lambda: run.pools.look_after.pop("l0")),
                            (t0 + 3, lambda: run.pools.gated.__setitem__("l0", ("x", t0 + 50))),
                            (t0 + 4, lambda: run.pools.gated.__setitem__("l0", ("x", t0 - 5)))]:
            if mutate: mutate()
            new, old = run.pools.wants_slot("l0", now), run.pools._wants_slot("l0", now)
            assert new == old, f"wants_slot memo served {new} where the fresh check says {old} at now={now:.1f}"
            tn, to = run.pools.pool_yield_targets("l0", now), run.pools._pool_yield_targets("l0", now)
            assert tn == to, f"pool_yield_targets memo served {tn} where the fresh check says {to} at now={now:.1f}"


def test_pass_memos_see_a_halt_written_between_two_asks(swarm_stack, tmp_path):
    """Review: paid_halted (and wants_slot/slot_cap/pool_yield/targets) was memoised per lane for the whole pass, so a
    PAID_STOP.json written mid-pass was ignored until the next pass. The key now changes with the file stamp and state."""
    lanes = {f"l{i}": lane(model=f"m{i}/x", gateway=f"g{i}", cap=2, pool="p",
                           budget_jobs=100, reset="daily", paid=True, daily_usd=5) for i in range(4)}
    st = swarm_stack(lanes)
    run = st.load("run")
    run.pools.R["bounds"] = {k: [0, 5] for k in lanes}
    run.pools.active = {k: 2 for k in lanes}; run.pools.active["l0"] = 0
    run.pools.paused, run.pools.backoff, run.pools.gated, run.pools.look_after, run.pools.lane_stops = {}, {}, {}, {}, {}
    stop = st.root / "PAID_STOP.json"
    day = time.strftime("%Y-%m-%d", time.gmtime())
    t0 = time.time()
    with run.pools.claim_pass():
        assert run.pools.paid_halted("l0") is False
        before = {name: fn(*a) for name, fn, a in [
            ("paid", run.pools.paid_halted, ("l0",)),
            ("wants", run.pools.wants_slot, ("l0", t0)),
            ("slot", run.pools.slot_cap, ("l1",)),
            ("yield", run.pools.pool_yield, ("l1",)),
            ("targets", run.pools.pool_yield_targets, ("l1", t0))]}
        stop.write_text(json.dumps({"day": day, "lanes": ["l0"], "limit": 5, "spend": {"l0": 10.0}}))
        after = {name: fn(*a) for name, fn, a in [
            ("paid", run.pools.paid_halted, ("l0",)),
            ("wants", run.pools.wants_slot, ("l0", t0)),
            ("slot", run.pools.slot_cap, ("l1",)),
            ("yield", run.pools.pool_yield, ("l1",)),
            ("targets", run.pools.pool_yield_targets, ("l1", t0))]}
        fresh = {"paid": run.pools._paid_halted("l0"), "wants": run.pools._wants_slot("l0", t0),
                 "slot": run.pools._slot_cap("l1"), "yield": run.pools._pool_yield("l1"),
                 "targets": run.pools._pool_yield_targets("l1", t0)}
    assert after["paid"] is True, "a halt written mid-pass was ignored by paid_halted"
    assert after["wants"] is False, "wants_slot served the pre-halt answer for the rest of the pass"
    for name in after:
        assert after[name] == fresh[name], f"{name} memo served {after[name]} where the fresh check says {fresh[name]}"
        if name in ("wants", "slot"):
            assert after[name] != before[name], f"{name} did not change after the halt: {before[name]}"
