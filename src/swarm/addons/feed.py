"""Feed fairness for pool lanes: 24 h jobs vs cap-weighted fair share, starvation guard, prime priority."""
import contextlib, datetime as dt, json, pathlib, sqlite3, time

from swarm.core import telemetry

BONUS = 2


def lane_counts(root, now=None, hours=24):
    """{lane: jobs} in the last hours from the telemetry store; {} when the db or table is missing."""
    since = dt.datetime.fromtimestamp((time.time() if now is None else now) - hours * 3600, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    p = telemetry.db_path(root)
    if not p.exists(): return {}
    try:
        with contextlib.closing(sqlite3.connect(f"file:{p}?mode=ro", uri=True)) as con:
            return {lane: n for lane, n in con.execute("SELECT lane, count(*) FROM jobs WHERE ended>=? GROUP BY lane", (since,))}
    except sqlite3.Error: return {}


def fair_shares(ready, counts, seven):
    """ready {lane: cap} -> {lane: fair 24 h jobs}; cap-weighted split, 2x weight while the lane is under TOO_FEW 7-day jobs."""
    from swarm.addons.reports import MIN_JOBS as TOO_FEW
    weights = {k: max(1, cap or 0) * (BONUS if seven.get(k, 0) < TOO_FEW else 1) for k, cap in ready.items()}
    total_w = sum(weights.values())
    if not total_w: return {}
    jobs = sum(counts.get(k, 0) for k in ready)
    return {k: jobs * w / total_w for k, w in weights.items()}


def starved(ready, counts, fair):
    """Ready lanes with fewer than their fair share of the last 24 h jobs."""
    return {k for k in ready if counts.get(k, 0) < fair.get(k, 0)}


def holds(root, now=None):
    try:
        return {gw: until for gw, until in json.loads((pathlib.Path(root) / "pauses.json").read_text()).get("holds", {}).items()
                if until > (time.time() if now is None else now)}
    except (OSError, ValueError, AttributeError): return {}


def pool_ready(lanes, root, now=None):
    """{pool: {lane: cap}} for healthy, unheld, under-cap, non-fallback pool lanes."""
    now = time.time() if now is None else now; held = holds(root, now); pools = {}
    for k, L in lanes.items():
        gw, cap = L.get("gateway"), L.get("cap", 0)
        if L.get("fallback") or not L.get("pool") or cap <= 0 or held.get(k, 0) > now or (gw and held.get(gw, 0) > now): continue
        pools.setdefault(L["pool"], {})[k] = cap
    return pools


def fairness(lanes, root, now=None):
    """(counts, seven, fair) over ready pool lanes."""
    now = time.time() if now is None else now; counts, seven = lane_counts(root, now), lane_counts(root, now, hours=7 * 24)
    fair = {}
    for ready in pool_ready(lanes, root, now).values(): fair.update(fair_shares(ready, counts, seven))
    return counts, seven, fair


def status_line(lanes, root, now=None):
    """One line of per-lane 24 h jobs vs fair share for `swarm status`."""
    counts, seven, fair = fairness(lanes, root, now)
    return "24h jobs/fair: " + (", ".join(f"{k} {counts.get(k, 0)}/{fair[k]:.1f}" for k in sorted(fair)) or "no ready pool lanes")

