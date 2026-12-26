from __future__ import annotations

import re
import subprocess

GIT = None   # addons.reports points this at its own _git_out so git-call spies see every call


def _git_default(repo, *a):
    try: return subprocess.run(["git", "-C", str(repo or "."), *a], capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.TimeoutExpired): return ""


def _git_out(repo, *a):
    return (GIT or _git_default)(repo, *a)


_FIXSUBJ = re.compile(r"^(?:fix|hotfix|revert)\b", re.I)
_REVERT = re.compile(r"(?m)^This reverts commit ([0-9a-f]{40})\b")


def _repo_main(repo, cache):
    key = ("main", repo)
    if key in cache: return cache[key]
    ref = _git_out(repo, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD").strip().removeprefix("origin/")
    for b in (ref, "main", "master"):
        if b and _git_out(repo, "rev-parse", "-q", "--verify", "refs/heads/" + b).strip(): cache[key] = b; return b
    cache[key] = ""
    return ""


def _rework_history(repo, main, cache):
    key = ("history", repo, main)
    if key in cache: return cache[key]
    log = _git_out(repo, "log", "--format=%H%x1f%P%x1f%ct%x1f%B%x1e", main)
    rx = re.compile(r"([0-9a-f]{40})\x1f([0-9a-f ]*)\x1f(\d+)\x1f(.*?)\x1e", re.S)
    commits, order, reverts, reverted, fixes = {}, [], {}, set(), []
    for m in rx.finditer(log):
        sha, ct, body = m.group(1), int(m.group(3)), m.group(4)
        commits[sha] = (ct, body, m.group(2).split()); order.append(sha)
        t = set(_REVERT.findall(body))
        if t: reverts[sha] = t
        if sha not in reverted: reverted |= t
        if _FIXSUBJ.match(body.lstrip().split("\n", 1)[0]): fixes.append(sha)
    cache[key] = (commits, order, fixes, reverts, reverted, {})
    return cache[key]


def _read_files(repo, shas, files_cache):
    """Fill files_cache with {sha: files it changed} for the commits not in it yet, 500 to a git call."""
    todo = [s for s in dict.fromkeys(shas) if s not in files_cache]
    for i in range(0, len(todo), 500):
        out = _git_out(repo, "show", "--diff-merges=first-parent", "--no-color", "--name-only", "--format=%x00%H", *todo[i:i + 500])
        for part in out.split("\0")[1:]:
            sha, *files = part.splitlines()
            files_cache[sha] = {f for f in files if f.strip()}


def _rework_ancestors(repo, main, sha, commits, cache):
    key = ("ancestors", repo, main, sha)
    if key in cache: return cache[key]
    if sha in commits:
        seen, stack = set(), [sha]
        while stack:
            cur = stack.pop()
            if cur in seen: continue
            ck = ("ancestors", repo, main, cur)
            if cur != sha and ck in cache: seen |= cache[ck]; continue
            seen.add(cur)
            stack.extend(commits.get(cur, (0, "", ()))[2])
    else:
        seen = set(_git_out(repo, "rev-list", sha).split())
    cache[key] = seen
    return seen


def rework_counts(repo, shas, days=3, cache=None):
    """Classify landed shas by later main history: kept, fixed later (a later main commit within `days` whose subject starts
    fix/hotfix/revert touches a same file) or reverted ('This reverts commit <sha>' in a later message; a revert that was
    itself reverted leaves the commit kept). One history read and one file read per repo; returns {landed, kept, fixed, reverted, reworked_pct}."""
    repo, main = str(repo or ""), ""
    cache = {} if cache is None else cache
    shas = [s for s in dict.fromkeys(str(x) for x in shas or () if x)]
    out = {"landed": len(shas), "kept": 0, "fixed": 0, "reverted": 0, "reworked_pct": 0.0}
    if not (repo and shas): out["kept"] = len(shas); return out
    main = _repo_main(repo, cache)
    if not main: out["kept"] = len(shas); return out
    commits, order, fixes, reverts, reverted, files_cache = _rework_history(repo, main, cache)
    fixes = [(c, commits[c][0]) for c in fixes if c not in reverted and not any(t in reverted for t in reverts.get(c, ()))]
    later = {}   # landed sha -> the later fixes that may have reworked it
    for sha in shas:
        if sha in reverted: out["reverted"] += 1; continue
        later[sha] = []
        if not (rec := commits.get(sha)): continue
        anc = _rework_ancestors(repo, main, sha, commits, cache)
        later[sha] = [c for c, ct in fixes if ct <= rec[0] + days * 86400 and c not in anc]
    _read_files(repo, [s for sha, cs in later.items() if cs for s in (sha, *cs)], files_cache)
    for sha, cs in later.items():
        mine = files_cache.get(sha) or set()
        out["fixed" if any(mine & (files_cache.get(c) or set()) for c in cs) else "kept"] += 1
    if out["landed"]: out["reworked_pct"] = round(100.0 * (out["fixed"] + out["reverted"]) / out["landed"], 1)
    return out
