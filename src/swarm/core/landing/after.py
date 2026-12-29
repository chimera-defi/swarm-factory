"""Trace helpers on the landing side: after-landing outcomes for landed rows and hand-merged branch proof."""
import bisect
import collections
import datetime as dt
import pathlib
import re


def _epoch(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%MZ")


def _git_log_pairs(cwd, rev_range):
    """[(sha, full message)] newest first from one git log call; [] when git cannot answer."""
    from swarm.core.landing import state as _lstate
    r = _lstate.run_git(cwd, "log", "--format=%H%x00%B%x1e", rev_range, timeout=60, errors="replace")
    if r is None or r.returncode != 0: return []
    out = []
    for part in r.stdout.split("\x1e"):
        if "\x00" in part:
            sha, msg = part.split("\x00", 1)
            out.append((sha.strip(), msg))
    return out


def _reverters(repo, root, cache):
    """{reverted commit: revert commit} on repo's default branch, read once per repo; {} when git cannot answer."""
    from swarm.core.landing import proof as _proof, restack as _rebase
    cwd = repo if repo and pathlib.Path(repo).exists() else str(root)
    if cwd not in cache:
        try:
            main = _rebase.default_branch(cwd) or ""
            cache[cwd] = _proof.reverters(_git_log_pairs(cwd, f"refs/heads/{main}")) if main else {}
        except Exception:
            cache[cwd] = {}
    return cache[cwd]


def fill_after_lands(con, root=None):
    """NULL-only fill of lands after-landing outcomes: reverted_sha (proof.reverters over the repo main log), repaired_brief/repaired_ts (a later landed row naming the same ask or brief within 7 days) and asked_again_ts (a later job on the same ask or brief)."""
    root = pathlib.Path(root)
    cols = ("brief_id", "repo", "merge_sha", "job_row_id", "ts", "outcome", "reverted_sha", "repaired_brief", "repaired_ts", "asked_again_ts")
    have = {r[1] for r in con.execute("PRAGMA table_info(lands)")}
    if not {"reverted_sha", "repaired_brief", "asked_again_ts"} <= have: return 0
    cols = [c for c in cols if c in have]
    lands = [dict(zip(cols, r)) for r in con.execute(f"SELECT {', '.join(cols)} FROM lands WHERE outcome IS NULL ORDER BY ts, brief_id").fetchall()]
    # every lookup is built once: this runs on each ingest over thousands of landed rows, so no scan or query per pair
    ask_by_row, ask_by_brief, job_names = {}, {}, collections.defaultdict(list)
    by_ask, by_brief = collections.defaultdict(list), collections.defaultdict(list)
    for rid, job, brief, aid, ts in con.execute("SELECT id, job, brief_id, ask_id, coalesce(started, queued, ended) FROM jobs ORDER BY ended DESC, rowid DESC").fetchall():
        if aid:
            ask_by_row[rid] = aid
            ask_by_brief.setdefault(brief, aid)
        if ts:
            job_names[brief].append(job or "")
            by_brief[brief].append(ts)
            if aid: by_ask[aid].append(ts)
    for times in (*by_ask.values(), *by_brief.values()): times.sort()
    asks = [ask_by_row.get(l.get("job_row_id")) or ask_by_brief.get(l["brief_id"]) for l in lands]
    stamps = [l.get("ts") or "" for l in lands]
    same_ask = collections.defaultdict(list)
    for i, aid in enumerate(asks):
        if aid: same_ask[aid].append(i)
    offsets, parts, size = [], [], 0   # every landed row's brief and job names in ts order, searched with str.find
    for l in lands:
        part = "\n".join([l["brief_id"] or "", *job_names.get(l["brief_id"], [])]) + "\0"
        offsets.append(size); parts.append(part); size += len(part)
    offsets.append(size)
    hay, git_cache, updates = "".join(parts), {}, []
    for i, l in enumerate(lands):
        aid, brief, ts, merge = asks[i], l["brief_id"], l.get("ts"), l.get("merge_sha") or ""
        vals = {}
        if not l.get("reverted_sha") and merge:
            rev = _reverters(l.get("repo") or "", root, git_cache).get(merge)
            if rev: vals["reverted_sha"] = rev
        if not l.get("repaired_brief") and ts and brief:
            try: limit = _iso(_epoch(ts) + dt.timedelta(days=7))
            except ValueError: limit = ""
            lo, hi = bisect.bisect_right(stamps, ts), bisect.bisect_right(stamps, limit)
            hit = None
            at = hay.find(brief, offsets[lo], offsets[max(lo, hi)])
            while at >= 0:
                j = bisect.bisect_right(offsets, at) - 1
                if lands[j]["brief_id"] != brief: hit = j; break
                at = hay.find(brief, offsets[j + 1], offsets[hi])
            peers = same_ask.get(aid, [])
            for j in peers[bisect.bisect_left(peers, lo):]:
                if j >= hi or (hit is not None and j >= hit): break
                if lands[j]["brief_id"] != brief: hit = j; break
            if hit is not None: vals["repaired_brief"], vals["repaired_ts"] = lands[hit]["brief_id"], lands[hit]["ts"]
        if not l.get("asked_again_ts") and ts:
            later = []
            for times in (by_ask.get(aid, []), by_brief.get(brief, [])):
                k = bisect.bisect_right(times, ts)
                if k < len(times): later.append(times[k])
            if later: vals["asked_again_ts"] = min(later)
        if vals: updates.append((vals, brief))
    n = 0
    for vals, brief in updates:
        sets = ", ".join(f"{k}=?" for k in vals)
        n += con.execute(f"UPDATE lands SET {sets} WHERE brief_id=?", (*vals.values(), brief)).rowcount
    con.commit()
    return n


def landed_by_git(root, brief, rows):
    """The existing landing proof code, reused for a branch merged by hand: any attempt whose branch proof holds, or whose head_sha already sits on its repo's main, landed."""
    try:
        from swarm.core.landing import proof as _proof, state as _lstate
        from swarm.core.landing.restack import _g as _gg, git as _rg, default_branch as _dbr
        repo = None
        for r in rows:
            job = r.get("job") or ""
            m = re.match(r"cwd:\s*(\S+)", _lstate.brief_text(root, job) or "")
            cand = pathlib.Path(m.group(1)) if m else root / "work" / job
            if cand.is_dir(): repo = cand; break
        if repo is None: repo = root
        main = _dbr(repo) or "main"
        tip = _rg(repo, "rev-parse", main) or ""
        for r in rows:
            job, head = r.get("job") or "", r.get("head_sha") or ""
            if r.get("review") or not head: continue
            branch = f"lane/{job}-swarm"
            try:
                if _proof.landed_proof(str(repo), branch, main)[0]: return tip or head
            except Exception: pass
            try:
                if _gg(repo, "merge-base", "--is-ancestor", head, main)[0] == 0: return tip or head
            except Exception: pass
    except Exception: pass
    return None
