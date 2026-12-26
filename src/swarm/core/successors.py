"""Which job ids name the same work as an earlier one: retry series, -cont style suffixes, and the indexes scan() asks."""
import bisect, collections, functools, re

from swarm.core.queue import base

def sandbox_series(tid):
    """(prefix, n) of a sandbox retry series like name-sbx3-date; an unnumbered -sbx is attempt 1."""
    tid = base(tid)
    return (m[1], int(m[2] or 1)) if (m := re.match(r"(.*)-sbx(?:(\d+))?(?=-|$)", tid)) else ("", 0)


@functools.lru_cache(maxsize=200000)
def successor_job(bid, job):
    """True when job names the same work in one of the swarm's successor conventions."""
    job_base = base(job)
    if bid in _successor_keys(job_base):
        return True
    mine, n = sandbox_series(bid)
    other, m = sandbox_series(job_base)
    return bool(mine and other == mine and m > n)

def _successor_keys(job_base):
    parts = job_base.split("-")
    keys = {job_base} | {"-".join(parts[i:]) for i in range(1, len(parts))}
    if job_base.endswith("c") and len(job_base) > 1 and re.match(r"\d", job_base[-2]):
        keys.add(job_base[:-1] + "b")
    return keys


def _ok_successor_index(events):
    keys, by_n = {}, collections.defaultdict(dict)
    for ev in events:
        row = ev["row"]
        if len(row) <= 3 or not row[3].startswith("ok"):
            continue
        jb, seq = base(row[2]), ev["seq"]
        for k in _successor_keys(jb):
            keys[k] = max(keys.get(k, -1), seq)
        prefix, n = sandbox_series(jb)
        if prefix:
            by_n[prefix][n] = max(by_n[prefix].get(n, -1), seq)
    sb = {}
    for prefix, vals in by_n.items():
        ms, suff, top = [], [], -1
        for n in sorted(vals, reverse=True):
            top = max(top, vals[n])
            ms.append(n)
            suff.append(top)
        sb[prefix] = (ms[::-1], suff[::-1])
    return keys, sb


def _successor_ok(bid, after, keys, sandbox):
    if keys.get(bid, -1) > after:
        return True
    prefix, n = sandbox_series(bid)
    if prefix in sandbox:
        ms, suff = sandbox[prefix]
        i = bisect.bisect_right(ms, n)
        return i < len(ms) and suff[i] > after
    return False


def _active_successor_index(active_ids):
    keys, sandbox = set(), {}
    for tid in active_ids:
        jb = base(tid)
        keys.update(_successor_keys(jb) - {jb})
        prefix, n = sandbox_series(jb)
        if prefix:
            sandbox[prefix] = max(sandbox.get(prefix, 0), n)
    return keys, sandbox


def _active_successor_seen(bid, keys, sandbox):
    prefix, n = sandbox_series(bid)
    return bid in keys or bool(prefix and sandbox.get(prefix, 0) > n)


def _brief_successor_index(briefs):
    keys, sandbox = collections.defaultdict(list), collections.defaultdict(list)
    for tid in briefs:
        jb = base(tid)
        for k in _successor_keys(jb):
            keys[k].append(tid)
        prefix, n = sandbox_series(jb)
        if prefix:
            sandbox[prefix].append((n, tid))
    return keys, sandbox


def _successor_candidates(bid, keys, sandbox):
    prefix, n = sandbox_series(bid)
    out = list(keys.get(bid, ()))
    if prefix:
        out += [tid for m, tid in sandbox.get(prefix, ()) if m > n]
    return [tid for tid in dict.fromkeys(out) if tid != bid]
