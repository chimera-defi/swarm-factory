from __future__ import annotations

import re
import subprocess

from swarm.core.config import default_branch

GIT = None   # addons.reports points this at its own _git_out so git-call spies see every call

def _git_default(repo, *a):
    """Keep stdout even on nonzero exits for the history walk."""
    from swarm.core.landing import state as landing_state
    r = landing_state.git_proc(repo or ".", *a, text=True, timeout=120, unavailable=subprocess.CompletedProcess(a, 124, "", "git unavailable"))
    return r.stdout

def _git_out(repo, *a):
    return (GIT or _git_default)(repo, *a)
_FIXSUBJ = re.compile(r"^(?:fix|hotfix|revert)\b", re.I)
_REVERT = re.compile(r"(?m)^This reverts commit ([0-9a-f]{40})\b")
_INDEX_WORDS = {"index", "indexes", "list", "lists", "ledger", "ledgers", "roster", "rosters", "manifest", "manifests",
                "table", "tables", "require", "requires", "requirements"}
_INDEX_EXTS = {"tsv", "csv", "json", "jsonl", "jsonc", "toml", "yaml", "yml", "ini"}

def _idx(f):
    """A shared list/index file: a word of the basename says so, or the extension is a data/config one."""
    stem, _, ext = f.rsplit("/", 1)[-1].lower().rpartition(".")
    return ext in _INDEX_EXTS or bool(_INDEX_WORDS & set(re.split(r"[^a-z]+", stem or ext)))


def _over(a, b):
    ra, rb = a[0] + a[1], b[0] + b[1]
    return any(x[0] <= y[1] and y[0] <= x[1] for x in ra for y in rb)

def _repo_main(repo, cache):
    key = ("main", repo)
    if key not in cache:
        cache[key] = default_branch(repo)
    return cache[key]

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
    todo = [s for s in dict.fromkeys(shas) if s not in files_cache]
    for i in range(0, len(todo), 500):
        out = _git_out(repo, "show", "--diff-merges=first-parent", "--no-color", "--name-only", "--format=%x00%H", *todo[i:i + 500])
        for part in out.split("\0")[1:]:
            sha, *files = part.splitlines()
            files_cache[sha] = {f for f in files if f.strip()}

def _read_lines(repo, shas, lines_cache):
    todo = [s for s in dict.fromkeys(str(x) for x in shas or () if x) if (repo, s) not in lines_cache]
    for i in range(0, len(todo), 200):
        out = _git_out(repo, "show", "--diff-merges=first-parent", "--unified=0", "--no-color", "--format=@@S %H", *todo[i:i + 200])
        sha, file, old, new, header, gone = None, None, [], [], False, None
        def flush():
            if sha and file is not None: lines_cache.setdefault((repo, sha), {})[file] = (tuple(old), tuple(new))
        for ln in out.splitlines():
            if ln.startswith("@@S "):
                flush(); sha, file, old, new, header = ln[4:].strip(), None, [], [], False
            elif ln.startswith("diff --git "):
                flush(); file, old, new, header, gone = None, [], [], True, None   # the key comes from the ---/+++ lines
            elif header and ln.startswith("--- a/"):
                gone = ln[6:].split("\t")[0]
            elif header and ln.startswith("+++ "):
                file = ln[6:].split("\t")[0] if ln.startswith("+++ b/") else gone   # deletion: +++ /dev/null
            elif file and ln.startswith("@@"):
                m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", ln)
                header = False
                if m:
                    s1, c1, s2, c2 = (int(m.group(i) or 1) for i in range(1, 5))
                    if c1: old.append((s1, s1 + c1 - 1))
                    if c2: new.append((s2, s2 + c2 - 1))
        flush()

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
    """Classify landed shas by later main history: kept, fixed later (a later main commit within `days` whose subject starts fix/hotfix/revert
    touches a same file, a shared list or index file only when its changed lines overlap, ignored when the two changes share no other file) or reverted
    ('This reverts commit <sha>' in a later message; a revert that was itself reverted leaves the commit kept; a direct revert always counts)."""
    repo, main = str(repo or ""), ""
    cache = {} if cache is None else cache
    lines_cache = cache.setdefault("_lines", {})
    shas = [s for s in dict.fromkeys(str(x) for x in shas or () if x)]
    out = {"landed": len(shas), "kept": 0, "fixed": 0, "reverted": 0, "reworked_pct": 0.0}
    if not (repo and shas): out["kept"] = len(shas); return out
    main = _repo_main(repo, cache)
    if not main: out["kept"] = len(shas); return out
    commits, order, fixes, reverts, reverted, files_cache = _rework_history(repo, main, cache)
    fixes = [(c, commits[c][0]) for c in fixes if c not in reverted and not any(t in reverted for t in reverts.get(c, ()))]
    later = {}
    for sha in shas:
        if sha in reverted: out["reverted"] += 1; continue
        later[sha] = []
        if not (rec := commits.get(sha)): continue
        anc = _rework_ancestors(repo, main, sha, commits, cache)
        later[sha] = [c for c, ct in fixes if ct <= rec[0] + days * 86400 and c not in anc]
    _read_files(repo, [s for sha, cs in later.items() if cs for s in (sha, *cs)], files_cache)
    need = [s for sha, cs in later.items() if cs for c in cs if any(_idx(f) for f in (files_cache.get(sha) or set()) & (files_cache.get(c) or set())) for s in (sha, c)]
    _read_lines(repo, need, lines_cache)
    for sha, cs in later.items():
        mine = files_cache.get(sha) or set()
        hit = False
        for c in cs:
            if sha in reverts.get(c, ()): hit = True; break
            cf = files_cache.get(c) or set()
            shared = mine & cf
            if not shared: continue
            index = [f for f in shared if _idx(f)]
            if [f for f in shared if not _idx(f)]: hit = True; break
            lr = lines_cache.get((repo, c), {})
            if any(_over(lines_cache.get((repo, sha), {}).get(f, ((), ())), lr.get(f, ((), ()))) for f in index): hit = True
            if hit: break
        out["fixed" if hit else "kept"] += 1
    if out["landed"]: out["reworked_pct"] = round(100.0 * (out["fixed"] + out["reverted"]) / out["landed"], 1)
    return out
