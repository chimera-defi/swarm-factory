"""Trace helpers on the landing side: after-landing outcomes for landed rows and hand-merged branch proof."""
import logging
import bisect
import collections
import datetime as dt
import hashlib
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


_CHAIN_TAIL = re.compile(r"(?:-cont|-retry|-rq\d*|-again\d*|-r\d+)+$")
_FIX_TAIL = re.compile(r"-fix(?:\d+|-\d+)?$")


def _repair_base(name):
    """A brief id with its fix and retry-chain tails stripped: fx-<id>, <id>-fix[digits|-MMDD] and
    trailing -cont/-retry/-rq/-again/-r rounds (in any order) all reduce to <id>; anything else,
    including a plain follow-up suffix, is its own base."""
    x = (name or "").removeprefix("fx-")
    while True:
        y = _FIX_TAIL.sub("", _CHAIN_TAIL.sub("", x))
        if y == x: return x
        x = y


def _reverter_file(root, cwd):
    h = hashlib.sha256(str(pathlib.Path(cwd).resolve()).encode()).hexdigest()[:32]
    return pathlib.Path(root) / "reverters" / f"{h}.json"


def _merge_reverters(old, new):
    """Merge newer incremental revert rows into an older {reverted: revert} map with the same newest-first semantics."""
    out = dict(new)
    for gone, rev in (old or {}).items():
        if rev not in new: out.setdefault(gone, rev)   # a newer revert of the old revert removes the old revert's effect
    return out


def _reverters(repo, root, cache):
    """{reverted commit: revert commit} on repo's default branch, incrementally cached by immutable main-tip state."""
    from swarm.core.landing import proof as _proof, restack as _rebase, state as _lstate
    cwd = repo if repo and pathlib.Path(repo).exists() else str(root)
    if cwd not in cache:
        try:
            main = _rebase.default_branch(cwd) or ""
            tip = _rebase.git(cwd, "rev-parse", "--verify", "-q", f"refs/heads/{main}") if main else ""
            if not tip: raise ValueError("no main tip")
            path = _reverter_file(root, cwd)
            saved = _lstate.json_read(path, {})
            oldmain, oldmap = (saved.get("main"), saved.get("reverts")) if isinstance(saved, dict) else (None, None)
            oldmap = oldmap if isinstance(oldmap, dict) else {}
            incremental = bool(oldmain and oldmain != tip and _rebase._g(cwd, "merge-base", "--is-ancestor", oldmain, tip)[0] == 0)
            if oldmain == tip:
                got = dict(oldmap)
            else:
                rev_range = f"{oldmain}..{tip}" if incremental else f"refs/heads/{main}"
                new = _proof.reverters(_git_log_pairs(cwd, rev_range))
                got = _merge_reverters(oldmap, new) if incremental else new
            if oldmain != tip:
                path.parent.mkdir(parents=True, exist_ok=True)
                _lstate.json_write(path, {"main": tip, "reverts": got})
            cache[cwd] = got
        except Exception:
            cache[cwd] = {}
    return cache[cwd]


def fill_after_lands(con, root=None):
    """NULL-only fill of lands after-landing outcomes: reverted_sha (proof.reverters over the repo main log), repaired_brief/repaired_ts (a real repair of this landing within 7 days: a later landed row that is a fix of this brief by id or retry chain, names this merge sha in its brief id, branch or job names, or lands on the same ask / names this brief after this landing was reverted) and asked_again_ts (a later job on the same ask or brief). Rows already filled by the old same-ask-or-brief rule are not rewritten here: migration 38 (telemetry_schema) clears repaired_brief/repaired_ts once, and this fill then refills them under the narrowed rule; asked_again_ts is never cleared."""
    root = pathlib.Path(root)
    cols = ("brief_id", "repo", "branch", "merge_sha", "job_row_id", "ts", "outcome", "reverted_sha", "repaired_brief", "repaired_ts", "asked_again_ts")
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
    segs, cand_bases = [], []   # per landed row: its brief id, branch and job names as one text, and each name's repair base
    for l in lands:
        names = [l["brief_id"] or "", *job_names.get(l["brief_id"], [])]
        branch = l.get("branch") or ""
        if branch:
            names += [branch, branch.removeprefix("lane/").removesuffix("-swarm")]
        segs.append("\n".join(names))
        cand_bases.append([(_repair_base(n), n) for n in dict.fromkeys(names) if n])
    git_cache, updates = {}, []
    base_candidates = collections.defaultdict(list)   # repair base -> landing indexes whose names reduce to it
    merge_subs = set()   # every 10-character substring of a branch/brief/job name: the usual negative merge-sha probe is O(1)
    for j, (seg, pairs) in enumerate(zip(segs, cand_bases)):
        for b in {b for b, _n in pairs}: base_candidates[b].append(j)
        for token in set(seg.splitlines()):
            if len(token) >= 10:
                for k in range(len(token) - 9): merge_subs.add(token[k:k + 10])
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
            base = _repair_base(brief)
            reverted = bool(l.get("reverted_sha") or vals.get("reverted_sha"))
            hit = None
            if reverted:   # rare: keep the one row-order scan for the three repair evidence kinds together
                for j in range(lo, hi):
                    if lands[j]["brief_id"] == brief: continue
                    seg = segs[j]
                    if (merge and len(merge) >= 4 and (merge in seg or (len(merge) > 10 and merge[:10] in seg))) \
                            or any(b == base and n != brief for b, n in cand_bases[j]) \
                            or (aid and asks[j] == aid) or brief in seg:
                        hit = j; break
            else:
                base_hit = None
                cands = base_candidates.get(base, ())
                for j in cands[bisect.bisect_left(cands, lo):]:
                    if j >= hi: break
                    if lands[j]["brief_id"] != brief and any(b == base and n != brief for b, n in cand_bases[j]):
                        base_hit = j; break
                end = base_hit if base_hit is not None else hi   # merge evidence only wins when it is earlier than the base hit
                probe = merge[:10] if len(merge) >= 10 else ""
                maybe_merge = bool(merge and len(merge) >= 4 and (len(merge) < 10 or probe in merge_subs))
                if maybe_merge:
                    for j in range(lo, end):
                        if lands[j]["brief_id"] == brief: continue
                        seg = segs[j]
                        if merge in seg or (len(merge) > 10 and probe in seg):
                            hit = j; break
                if hit is None: hit = base_hit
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
            except Exception as exc: logging.getLogger(__name__).debug("landed proof failed: %s", type(exc).__name__)
            try:
                if _gg(repo, "merge-base", "--is-ancestor", head, main)[0] == 0: return tip or head
            except Exception as exc: logging.getLogger(__name__).debug("merge-base check failed: %s", type(exc).__name__)
    except Exception as exc: logging.getLogger(__name__).debug("landed_by_git failed: %s", type(exc).__name__)
    return None
