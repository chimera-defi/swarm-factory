"""List swarm branches with commits ahead of the default branch and their review verdicts (repo, branch, ahead, v1, v2, READY, warning)."""
import logging
import bisect, concurrent.futures, contextvars, functools, os, pathlib, re, time
from swarm.core import brief as _brief, config, history, reviews as _rv, state_store as _store, telemetry_parse as _tp
from swarm.core.landing import proof as lp, restack, review as landing_review, state as landing_state, reject as _rej
from swarm.core.paths import CODE, ROOT, MAX_ID, _fit_core, _review_core, fit_id, fit_parts_id, id_name, job_of, review_starts, review_stem_matches   # noqa: F401  (callers read CODE here)

_TIDY_REAP = None   # ops_loop.tidy_reap, set by swarm.app
_CONFLICT_REBASE = None   # (root, repo, br, base, tid, bid, warn, fork, owner) -> queues the one rebase brief; set by swarm.app, ready may not import the train modules


RX = re.compile(r"VERDICT\s*:", re.I)
RV_ROW_WORKERS = 4   # reviewer branches checked at once per repo: git waits on the host, so four overlap on two cores


def parse_verdict(text):
    val = landing_review.parse_verdict(text)
    return None if val == "unreadable" else ("drop" if val == "fix" else val)


def review_outcome(text):
    """(land|drop|None, the deciding line) of a review log; fix counts as drop for the lander."""
    val, hit = landing_review.review_outcome(text)
    return ("drop" if val == "fix" else val, hit)


def final_message(text, limit=6000):
    """What the agent said last: the text after opencode's last colour code (its tool lines), else the end of the log."""
    if _tp.oc2_events(text): return _tp.oc2_final(text)[-limit:].strip()
    return (text or "").rsplit("\x1b[0m", 1)[-1][-limit:].strip()


def absent_drop(text):
    """True when a drop verdict only says the reviewed branch/commit was absent from that checkout: no verdict, not a drop."""
    return landing_review.absent_drop(text)


def wants_fix(text):
    """True when the deciding line asks for a fix (not a drop of the branch)."""
    val, line = review_outcome(text)
    return val == "drop" and not re.search(r"(?i)\b(?:drop|reject\w*)\b", line)   # anything else that is not a land asks for work
def git(d, *a):
    return landing_state.git_str(d, *a)
OK_END = ("ok", "reviewed")   # a job that ended cleanly; a log from any other end (oom, fail, stopped, ...) is not a verdict
_STATES = {}   # status ledger path -> (mtime, size, states): verdict() runs once per branch and the ledger has 40k rows
def _log_states(root):
    """How each (job, lane)'s last attempt ended, from the status ledger; a log is named <job>.<lane>.log."""
    p = history.status_file(root)
    try:
        s = p.stat(); key = (s.st_mtime_ns, s.st_size)
        if (got := _STATES.get(str(p))) and got[0] == key: return got[1]
    except OSError: return {}
    out = history.state_map(p)
    _STATES[str(p)] = (key, out)
    return out


def _log_text(p):
    """Log text for a verdict: the last 128 KB when it already holds a verdict, else the whole log."""
    try:
        with open(p, "rb") as fh:
            fh.seek(0, 2); size = fh.tell(); fh.seek(max(0, size - 131072)); tail = fh.read().decode("utf-8", "replace")
    except OSError: return ""
    if size <= 131072 or parse_verdict(tail): return tail   # parse_verdict is empty, not "unreadable", when there is none
    try: return p.read_text(errors="replace")
    except OSError: return tail
_LISTS = {}   # directory -> (mtime_ns, names): out/ holds 30k files and was listed hundreds of times per review pass


def listing(d):
    """The names in a directory, listed again only when its mtime moves (every add, remove and rename does)."""
    try:
        stamp = os.stat(d).st_mtime_ns
        if (got := _LISTS.get(str(d))) and got[0] == stamp: return got[1]
        names = frozenset(os.listdir(d))
    except OSError: return frozenset()
    if time.time_ns() - stamp > 1_000_000_000: _LISTS[str(d)] = (stamp, names)   # a second change within the clock's tick would keep this mtime
    return names


@functools.lru_cache(maxsize=16)   # review_fixes walks five folders per task
def _ordered(names):
    return sorted(names)


_ORDERED_IDS = {}   # id -> (exact names object, sorted tuple): listing() reuses one large frozenset, and hashing it for an lru key costs more than the bisect


def _ordered_for(names):
    if type(names) is not frozenset: names = frozenset(names)
    key = id(names)
    got = _ORDERED_IDS.get(key)
    if got and got[0] is names: return got[1]
    ordered = tuple(sorted(names))
    if len(_ORDERED_IDS) >= 16: _ORDERED_IDS.pop(next(iter(_ORDERED_IDS)))
    _ORDERED_IDS[key] = (names, ordered)
    return ordered


def starting(names, stem):
    """The names that begin with stem, found by bisection instead of a regex over every file."""
    ordered = _ordered_for(names)
    for i in range(bisect.bisect_left(ordered, stem), len(ordered)):
        if not ordered[i].startswith(stem): return
        yield ordered[i]


NOTE_ONLY = ".nocheckout"   # out/<job>.<lane>.nocheckout: that log's verdict is a note, not a review


def _verdict_logs(prefix, tid, root, names=None, only=None, states=None):
    """(log name, job, lane) of this job's review logs that ended ok, in name order. A batch caller may pass one states snapshot."""
    cand, root = [], pathlib.Path(root or ROOT)
    if names is None: names = listing(root / "out")
    seen = set()
    for start in review_starts(tid, prefix):
        for n in starting(names, start):
            if n in seen: continue
            seen.add(n)
            if not n.endswith(".log") or n.endswith(".box.log"): continue   # a box log quotes older verdicts
            job, sep, lane = n[:-4].partition(".")
            if not sep or not review_stem_matches(job, tid, prefix + "-"): continue
            if only is not None and job not in only: continue
            if n[:-4] + NOTE_ONLY in names: continue   # a land from a lane that could not run the code (gates.report_review)
            cand.append((n, job, lane))
    if not cand: return []
    states = _log_states(root) if states is None else states
    return [(n, job, lane) for n, job, lane in sorted(cand) if (states.get((job, lane)) is None or states[(job, lane)] in OK_END)]   # an oom/fail/stopped attempt's log is not a verdict


def verdict(prefix, tid, root=None, names=None, only=None):
    """The verdicts of this job's reviews, comma-joined, or "none". only: count just the review briefs with these ids."""
    root = pathlib.Path(root or ROOT)
    out = [v for n, _, _ in _verdict_logs(prefix, tid, root, names, only) if (v := parse_verdict(_log_text(root / "out" / n)))]
    return ",".join(out) or "none"


def newest_verdict(tid, root=None, names=None):
    """The verdict of the newest review log of this job (rv or rv2, by file time): "drop" or "land", "" when none. A later verdict replaces an earlier one."""
    root = pathlib.Path(root or ROOT)
    got = []
    for p in ("rv", "rv2"):
        for n, _, _ in _verdict_logs(p, tid, root, names):
            f = root / "out" / n
            if v := parse_verdict(_log_text(f)): got.append((os.stat(f).st_mtime_ns, v))
    return max(got, key=lambda g: (g[0], g[1] == "drop"))[1] if got else ""


def _asked(prefix, tid, root=None):
    """This review was asked for: a branch from before review.count was 2 has no second brief and waits for none."""
    root = pathlib.Path(root or ROOT)
    for d in ("queue", "taken", "done"):
        names = listing(root / d)
        for start in review_starts(tid, prefix):
            for n in starting(names, start):
                if n.endswith(".md") and review_stem_matches(n[:-3], tid, prefix + "-"): return True
    return False


CHANGED = "changed after its review"
ONE_OF_TWO = "waits for its second review"
NEWEST_DROP = "newest review verdict is drop"
LOCKFILE_ONLY = "lockfile-only"
LOCKFILE_RE = re.compile(r"^(?:uv\.lock|package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|Cargo\.lock|go\.sum|go\.work\.sum|poetry\.lock|Pipfile\.lock|Gemfile\.lock|composer\.lock|flake\.lock|pubspec\.lock)$")

def _lockfile_only(repo, base, br):
    """True when the branch changes only dependency lock files since it forked from base: not real work to list as READY."""
    files = [f for f in git(repo, "diff", "--no-renames", "--name-only", f"{base}...{br}").splitlines() if f]
    return bool(files) and all(LOCKFILE_RE.match(os.path.basename(f)) for f in files)
@functools.lru_cache(maxsize=8)
def _reviews_in(d, stamp):
    """Names of the review briefs in a brief directory; done/ holds thousands of files, so it is read once per change."""
    return tuple(n for n in os.listdir(d) if n.startswith("rv") and n.endswith(".md"))


_ONE_SUFFIX = re.compile(r"-(?:cont|retry|rq\d*|again\d*|r\d+|nodiff)$")


@functools.lru_cache(maxsize=8)
def _reviews_index(d, stamp):
    """(family candidate, core) -> review stems in a brief directory, built once per directory change so a job family
    looks up its own reviews instead of regex-matching every review file of done/ for every branch."""
    by_rest, by_core = {}, {}
    for n in _reviews_in(d, stamp):
        stem = n[:-3]
        for prefix in ("rv-", "rv2-"):
            if not stem.startswith(prefix): continue
            rest = stem[len(prefix):]
            cur = rest
            while cur:
                by_rest.setdefault((prefix, cur), []).append(stem)
                m = _ONE_SUFFIX.search(cur)
                if not m or m.start() == 0: break
                cur = cur[:m.start()]
            core, _tail = _review_core(stem, prefix)
            if core is not None: by_core.setdefault((prefix, core), []).append(stem)
    return by_rest, by_core


def _retry_tail_lens():
    """Possible lengths of a _RV_RETRY tail: '-rq' then any run of '-rq', '-retry' or '-cont' inside the id limit."""
    seen, cur = {3}, {3}
    while cur:
        nxt = {n + d for n in cur for d in (3, 6, 5) if n + d <= MAX_ID} - seen
        seen |= nxt; cur = nxt
    return sorted(seen)


_RETRY_TAIL_LENS = _retry_tail_lens()


def _reviews_for(d, stamp, tid):
    """Review stems in d that review_stem_matches(stem, tid, prefix) accepts, found by indexed lookup."""
    by_rest, by_core = _reviews_index(str(d), stamp)
    out = set()
    for prefix in ("rv-", "rv2-"):
        out.update(by_rest.get((prefix, tid), ()))
        base = tid.strip("-") or "x"
        cores = {tid, _fit_core(base, MAX_ID - len(prefix))}
        if len(tid) + len(prefix) > MAX_ID or "--" in tid:
            for L in _RETRY_TAIL_LENS:
                budget = MAX_ID - len(prefix) - L
                if budget >= 1: cores.add(_fit_core(base, budget))
        for core in cores:
            out.update(by_core.get((prefix, core), ()))
    return sorted(s for s in out if any(review_stem_matches(s, tid, p) for p in ("rv-", "rv2-")))
def recorded_file(root, stem):
    """Where the runner writes the commit a review started on."""
    return pathlib.Path(root) / "out" / f"{stem}.reviewed"


def _reads(root, stem):
    """The commit a review read: what the runner recorded at its start, else what its brief names; a continuation or retry without either reads what the one before it did."""
    while True:
        try: return recorded_file(root, stem).read_text().split()[0]
        except (OSError, IndexError): pass
        for d in ("done", "queue-merged"):
            text = landing_state.brief_text(root, stem, dirs=(d,), limit=4000)
            if sha := _brief.review_sha(text): return sha
        if (up := re.sub(r"-(cont|retry|nodiff)$", "", stem)) == stem: return ""
        stem = up
def _review_end(root, stem):
    """When this review's verdict was written (its newest log with one), 0 when it has none."""
    logs = (root / "out" / n for n in starting(listing(root / "out"), stem + ".") if n.endswith(".log") and not n.endswith(".box.log"))
    return max((os.stat(f).st_mtime for f in logs if parse_verdict(_log_text(f))), default=0)


def reviewed_as_is(repo, main, br, tid, root=None):
    """Review briefs of this job (stems) that read what br holds now, and those that read something else. One with no commit, recorded or named, is in neither unless br's tip is newer than its verdict."""
    root, now, other = pathlib.Path(root or ROOT), [], []
    after, old = [], []   # reviews with no commit: verdict written since br's tip, or before it
    if not (tree := git(repo, "rev-parse", "-q", "--verify", br + "^{tree}")): return now, other   # unreadable is unknown, not changed
    tip, forks = git(repo, "rev-parse", br), ()
    for f in (d / (stem + ".md") for d in (root / "done", root / "queue-merged") if d.is_dir() for stem in _reviews_for(d, d.stat().st_mtime_ns, tid)):
        if not (sha := _reads(root, f.stem)):
            if end := _review_end(root, f.stem): (old if int(git(repo, "log", "-1", "--format=%ct", br) or 0) > end else after).append(f.stem)
            continue
        if len(sha) < 40: sha = git(repo, "rev-parse", "-q", "--verify", sha + "^{commit}") or sha
        if sha != tip and not forks: forks = {git(repo, "merge-base", b, br) for b in (main, restack.default_branch(repo))} - {"", tip}   # a restack goes onto origin's main when local main is behind it; no fork point is the branch itself
        (now if sha == tip or any(lp.matches_tree(repo, fork, sha, tree) for fork in forks) else other).append(f.stem)
    if old: now, other = now + after, other + old   # an older one went stale: those written since the tip still cover it
    return now, other
def standing(repo, main, br, tid, root=None, names=None):
    """The review verdicts that count for what br holds now, and whether it changed after a review: then only reviews of its present content count."""
    same, other = reviewed_as_is(repo, main, br, tid, root)
    got = (verdict(p, tid, root, names, same if other else None) for p in ("rv", "rv2"))
    return [x for v in got for x in v.split(",") if x != "none"], bool(other)


def _two_block(repo, base, br, tid, root=None, names=None):
    """review.count 2: why the reviews of what br holds now do not both say land, or ""."""
    same, other = reviewed_as_is(repo, base, br, tid, root)
    cur = {p: verdict(p, tid, root, names, only=same if other else None).split(",") for p in ("rv", "rv2")}
    if any(v != ["none"] and "land" not in v or "drop" in v for v in cur.values()): return "a reviewer said drop"
    if any(v == ["none"] and _asked(p, tid, root) for p, v in cur.items()): return ONE_OF_TWO
    return ""


def policy_block(repo, base, br, tid, verdicts, root=None, names=None):
    """Why a branch carrying a land verdict must not land, or "" (drop, second review, lockfile-only, newest drop)."""
    root = pathlib.Path(root or ROOT)
    if names is None:
        try: names = sorted(p.name for p in (root / "out").iterdir())
        except OSError: names = []
    if config.review_rule()[0] and (why := _two_block(repo, base, br, tid, root, names)): return why
    if _lockfile_only(repo, base, br): return LOCKFILE_ONLY
    if newest_verdict(tid, root, names) == "drop": return NEWEST_DROP
    return ""

LANDED_F = lp.landed_file(ROOT)
LANDED = lp.landed_set(ROOT)  # proven-landed receipts (a hint only; proof decides)

def landed_set(root=None):
    return lp.landed_set(root or ROOT)


def rebase_spent(root, branch):
    """True when a rebase brief for this branch family is queued, running or already ran (one rebase per branch).
    A brief parked before it ever started was no attempt."""
    root = pathlib.Path(root)
    if restack.conflict_live_briefs(root, branch): return True
    started = {r.job_id for r in history.rows(history.status_file(root)) if r.status == "start"}
    t, fam = restack.tid(branch), restack.family(branch)
    # a queue-merged member counts through its carrier batch
    return any(p.stem.startswith(("rb-", "rbb-")) and (d == "done" or p.stem in started)
               and restack._brief_for_branch(p.stem, landing_state.brief_text(root, p.stem, dirs=(d,)), branch, t, fam)
               for d in ("done", "queue-parked") for p in (root / d).glob("*.md"))


@functools.lru_cache(maxsize=32)
def _dropped_branches_at(path, mtime_ns, size):
    return frozenset(c[0].strip() for c in landing_state.tsv_rows(pathlib.Path(path)) if c and c[0].strip() and c[0].strip() != "-")


def dropped_branches(root=None):
    """Branches with a deliberate drop row in dropped.tsv (first column); never land them."""
    p = pathlib.Path(root or ROOT) / "dropped.tsv"
    try: st = p.stat()
    except OSError: return set()
    return set(_dropped_branches_at(str(p), st.st_mtime_ns, st.st_size))


def _repo_of_branch(br):
    try: wts = sorted((ROOT / "work").iterdir())
    except OSError: return ""
    for w in wts:
        if w.is_dir() and git(str(w), "rev-parse", "--abbrev-ref", "HEAD") == br:
            if common := git(str(w), "rev-parse", "--git-common-dir"): return str(pathlib.Path(common).parent)
    return ""


def mark_landed(br, repo=None, main=None):
    """Append br to the landed ledger only after landed_proof; otherwise log the refused write."""
    repo = str(repo or _repo_of_branch(br) or "")
    if not repo:
        lp.log_no_landed(ROOT, br, "no repo")
        return False
    main = main or base_of(repo)
    if not lp.landed_add(ROOT, br, repo, main, status_file=history.status_file(ROOT), early=False):
        return False
    LANDED.add(br)
    return True
BASES = ("main", "master", "origin/main", "origin/master")
def base_of(repo, cache=None):
    """The repo's default branch ref; one lookup per repo when a caller passes a cache dict."""
    if cache is not None and repo in cache: return cache[repo]
    if lp.pass_active():
        b = next((b for b in BASES if lp._rev(repo, b)), "HEAD")
    else:
        b = next((b for b in BASES if git(repo, "rev-parse", "--verify", "-q", b)), "HEAD")
    if cache is not None: cache[repo] = b
    return b
def _job_states(root):
    out = {}
    for r in history.rows(history.status_file(root)):
        if r.job_id != "-" and not history._is_note(r): out.pop(r.job_id, None); out[r.job_id] = r.status   # ordered by latest row; a note row is not the job's outcome
    return out
def _reap(root, repo, branch):
    """Merged/dropped branch detected: remove its clean idle worktree right away (reuse ops_loop tidy helper)."""
    if _TIDY_REAP is None: return
    try: _TIDY_REAP(repo, [branch], root=root)
    except Exception as exc: logging.getLogger(__name__).debug("reap hook failed: %s", type(exc).__name__)


def _tidied(repos, states, cache=None):
    """Unmerged branches whose worktree is gone and whose chain (a, a-cont, ...) ended ok, one per chain: still work to land.
    An earlier attempt's branch stands in only when the last attempt has none of its own."""
    last, order = {job_of(ROOT, t): t for t in states}, {t: i for i, t in enumerate(states)}   # states run oldest to newest
    dropped = dropped_branches()
    for repo in repos:
        found = {}
        for line in git(repo, "for-each-ref", "--no-merged", base_of(repo, cache), "--format=%(refname:short)%09%(worktreepath)", "refs/heads/lane/*-swarm").splitlines():
            br, _, wt = line.partition("\t")
            tid = restack.tid(br); end = last.get(job_of(ROOT, tid))
            if br not in dropped and restack.OPEN.match(br) and states.get(end) == "ok" and f"lane/{end}-swarm" not in LANDED and (tid == end or not lp.lane_ref(repo, f"lane/{end}-swarm")):
                found[end] = max(found.get(end, (-2, "", "")), (order.get(tid, -1), br, wt))
        yield from ((end, br, repo) for end, (_, br, wt) in found.items() if not wt)
def train_branches(root=None):
    """Branch -> merge-train row from train.json ({} when there is none); the one reader for callers that need more than the state."""
    return landing_state.train_rows(root or ROOT)

def train_states(root=None):
    """Branch -> merge-train state from train.json (merged/empty branches are no longer READY)."""
    return {k: v.get("state", "") for k, v in train_branches(root).items() if isinstance(v, dict)}

def throwaway_repo(repo):
    """True for a scratch repo under ~/.local/state (self-improve scan folders): never READY or train material."""
    state = os.path.realpath(os.path.expanduser(str(config.site_path("local_state"))))
    p = os.path.realpath(repo)
    return p == state or p.startswith(state + os.sep)


def owned(by_repo):
    """by_repo (keyed by repo path) without the repos nobody owns: the train neither lists, tests nor merges those."""
    skip = config.unowned()
    return {repo: v for repo, v in by_repo.items() if os.path.basename(os.path.realpath(repo)) not in skip}


def owned_rows(rows):
    """Train rows (branch -> row) outside the repos nobody owns."""
    skip = config.unowned()
    return {b: v for b, v in rows.items() if os.path.basename(str(v.get("repo") or "").rstrip("/")) not in skip}


def listed_repos(cfg, root):
    """Repos whose tidied-away branches stay listed: every landing repo, plus any repo a tested train.json row waits in.
    Listing is not merging: the train merges auto repos only."""
    st = landing_state.train_rows(root)
    more = {os.path.realpath(v["repo"]) for v in st.values() if v.get("state") == "tested" and v.get("repo") and os.path.isdir(v["repo"])}
    return sorted(owned(dict.fromkeys(set(restack.landing_repos(cfg, root)) | more)))
def _worktree_map(wts):
    """{worktree path: (branch, repo)} from one git worktree list per repo named by the worktrees' .git files."""
    groups, index = {}, {}
    for w in wts:
        try:
            if not w.is_dir(): continue
            g = w / ".git"
            if not g.is_file(): continue
            text = g.read_text(errors="replace").strip()
            if not text.startswith("gitdir:"): continue
            gd = pathlib.Path(text[7:].strip())
            if not gd.is_absolute(): gd = w / gd
            gd = gd.resolve()
            if not gd.exists():
                index[str(w)] = index[os.path.realpath(str(w))] = None   # git would fail: no repository here
                continue
            cf = gd / "commondir"
            if cf.is_file():
                common = (gd / cf.read_text(errors="replace").strip()).resolve()
            elif gd.parent.name == "worktrees":
                common = gd.parent.parent
            else:
                continue
            repo = pathlib.Path(common).parent
            if not common.exists() or not repo.is_dir(): continue
            groups.setdefault(str(repo), []).append(w)
        except OSError:
            continue
    for repo in groups:
        porcelain = git(repo, "worktree", "list", "--porcelain")
        if not porcelain: continue
        cur = ""
        for line in porcelain.splitlines():
            if line.startswith("worktree "):
                cur = line[9:]
            elif cur and line.startswith("branch "):
                br = line[7:]
                if br.startswith("refs/heads/"): br = br[len("refs/heads/"):]
                index[cur] = index[os.path.realpath(cur)] = (br, repo)
            elif cur and line == "detached":
                index[cur] = index[os.path.realpath(cur)] = ("HEAD", repo)
            elif not line:
                cur = ""
    return index


def rows(repos=(), skip_no_code=True):
    """Branches of the worktrees in work/, plus tidied-away ones in repos. A job closed by `swarm drop` is never listed."""
    with lp.ref_pass():
        return _rows(repos, skip_no_code=skip_no_code)


def _rows(repos=(), skip_no_code=True):
    out, found = [], []
    try: wts = sorted((ROOT / "work").iterdir())
    except OSError: wts = []
    windex = _worktree_map(wts)
    states = _job_states(ROOT)
    dropped, unowned, two = dropped_branches(), config.unowned(), config.review_rule()[0]
    tstates = train_states(ROOT)
    cache, trees, vcache, attempts = {}, {}, {}, {}
    out_names = listing(ROOT / "out")   # one frozenset: starting() hashes it once, not per verdict
    def verdict_cached(prefix, tid):
        if (prefix, tid) not in vcache: vcache[prefix, tid] = verdict(prefix, tid, names=out_names)
        return vcache[prefix, tid]
    for w in wts:
        attempts.setdefault(restack.CHAIN.sub("", w.name), []).append(w.name)
        tid = w.name
        key = str(w) if str(w) in windex else os.path.realpath(str(w))
        if key in windex:
            got = windex[key]
            if got is None: continue
            br, repo = got
            if br != "HEAD" and not lp._rev(repo, "refs/heads/" + br): br = ""   # unborn/deleted branch: as git rev-parse fails
        else:
            br = git(str(w), "rev-parse", "--abbrev-ref", "HEAD")
            common = git(str(w), "rev-parse", "--git-common-dir")
            repo = str(pathlib.Path(common).parent) if common else ""
        if br in dropped or not br.startswith("lane/") or br.startswith(("lane/rv-", "lane/rv2-")) or br.endswith("-train") or not repo or tid.startswith(("rv-", "rv2-", "train-")):
            continue
        found.append((tid, br, repo))
    tidied = list(_tidied(repos, states, cache))
    for tid, br, repo in found + tidied:
        if br in dropped or states.get(tid) == "dropped" or throwaway_repo(repo): continue
        base = base_of(repo, cache)
        if br in LANDED:
            ok, how = lp.landed_proof(repo, br, base, status_file=history.status_file(ROOT))
            if ok:
                _reap(ROOT, repo, br)
                continue
            lp.log_no_landed(ROOT, br, how)   # a stale landed-ledger row must not hide real unmerged work
        ahead = git(repo, "rev-list", "--count", f"{base}..{br}") or "?"
        # content already on base is a landing candidate only when the branch tip itself proves landed
        if (repo, base) not in trees: trees[repo, base] = git(repo, "rev-parse", f"{base}^{{tree}}")
        base_tree = trees[repo, base]
        if ahead not in ("0", "?") and base_tree and lp.matches_tree(repo, base, br, base_tree):
            if mark_landed(br, repo, base):
                _reap(ROOT, repo, br)
                continue
            if (tid, br, repo) in tidied: continue   # nothing left to land
        if skip_no_code and landing_state.report_only_or_empty(repo, br, base, live_work=os.path.realpath(repo) == os.path.realpath(ROOT)): continue   # machinery output or no-op: nothing a landing owner may merge
        if os.path.basename(os.path.realpath(repo)) in unowned: continue   # after the landed checks, so a finished worktree is still cleared
        vtid = job_of(ROOT, tid)   # continuations share the logical job's one review
        state = states.get(tid)
        owns = (state == "ok") if state is not None else (tid != vtid or len(attempts.get(vtid, [tid])) == 1)
        v1, v2 = (verdict_cached("rv", vtid), verdict_cached("rv2", vtid)) if owns else ("none", "none")   # a continuation's verdict never leaks onto its failed predecessor
        vs = [x for x in (v1 + "," + v2).split(",") if x != "none"]
        skip_docs = not vs and owns and state == "ok" and _rv.docs_review_skip(repo, base, br, vtid)
        ready = "READY" if ("land" in vs or skip_docs) and ahead not in ("0", "?") and tstates.get(br) not in ("merged", "empty") else ""
        rejected_why = ""
        if ready:
            bad, why = _rej.rejected(ROOT, repo, br, base)
            if bad:
                ready = ""
                rejected_why = f"rejected: {why}"
        warn = rejected_why or ("warning: drop verdict also present" if ready and "drop" in vs else "")
        if ready and two and any(v == "none" and _asked(p, vtid) for p, v in (("rv", v1), ("rv2", v2))): ready, warn = "", ONE_OF_TWO
        if ready:   # the train merges what was reviewed: a verdict on an older state of the branch does not count
            now, changed = standing(repo, base, br, vtid, names=out_names)
            if changed and "land" not in now: ready, warn = "", CHANGED
            elif two and (why := _two_block(repo, base, br, vtid, names=out_names)): ready, warn = "", why
            elif _lockfile_only(repo, base, br): ready, warn = "", LOCKFILE_ONLY
        if ready and newest_verdict(vtid, ROOT, out_names) == "drop": ready, warn = "", NEWEST_DROP   # an older land does not outrank a newer drop or fix
        if ready and skip_no_code:  # LAND_READY refresh. The train handles its own conflicts, including dry runs.
            rc, _ = landing_state.merge_tree(repo, base, br, messages=False)
            if rc == 1:
                ready, warn = "CONFLICT", f"conflicts with {base}"
                bid = fit_parts_id("rb-", id_name(pathlib.Path(repo).name), restack.tid(br))
                if not rebase_spent(ROOT, br) and _CONFLICT_REBASE is not None:
                    owner = history.brief_owner(tid, landing_state.brief_text(ROOT, tid))
                    fork = git(repo, "merge-base", base, br)
                    _CONFLICT_REBASE(ROOT, repo, br, base, tid, bid, warn, fork, owner)
            elif rc:
                ready, warn = "", f"merge-tree failed ({rc})"
        out.append((pathlib.Path(repo).name, br, ahead, v1, v2, ready, warn, repo, tid))
    if not skip_no_code or dropped:
        out.extend(rv_land_candidates(ROOT, repos, out_names, kept_only=skip_no_code))
    return out


def save_table(root, cfg=None):
    """Rewrite LAND_READY.tsv with the current rows (what `swarm land-ready` prints). Returns the row count."""
    root = pathlib.Path(root)
    old = (ROOT, LANDED_F, LANDED)
    globals()["ROOT"], globals()["LANDED_F"], globals()["LANDED"] = root, lp.landed_file(root), lp.landed_set(root)
    try:
        cfg = cfg if cfg is not None else config.load().get("landing", {})
        got = rows(listed_repos(cfg, root))
        holds = restack._active_holds(cfg.get("hold"), time.time())
        held = [r for r in got if restack._covers(cfg.get("land_skip"), r[7]) or os.path.realpath(r[7]) in holds]
        got = [r for r in got if r not in held]
        text = "".join("\t".join(str(x) for x in r[:7]) + "\n" for r in got)
        if held: text += f"# held (nothing may land): {len(held)}\n"
        _store.record_ready(root, text)
        p = landing_state.ready_path(root)
        tmp = config._tmp_write(p, text)
        try:
            os.chmod(tmp, 0o644); os.replace(tmp, p)
        except BaseException:
            try: os.unlink(tmp)
            except OSError: pass
            raise
        return len(got)
    finally:
        globals()["ROOT"], globals()["LANDED_F"], globals()["LANDED"] = old


def _rv_job(br):
    """(reviewed build job id, its chain-stripped verdict id, the branch it reviewed) of an rv branch, else None."""
    rev = br.removeprefix("lane/").removesuffix("-swarm")
    m = re.match(r"rv\d*-(.+)$", rev or "")
    if not m: return None
    target = m[1].removesuffix("-nodiff")
    vtid = restack.CHAIN.sub("", target)
    cands = [f"lane/{target}-swarm"]
    stripped = re.sub(r"(-(?:cont|retry\d*|r\d+|rq))+$", "", target)
    if stripped != target: cands.append(f"lane/{stripped}-swarm")
    return target, vtid, cands


def rv_land_candidates(root, repos, out_names, *, kept_only=False):
    """Reviewer branches whose own code commits beyond the branch they reviewed must land.

    A reviewer job that ended land with fix commits on its lane/rv* branch leaves them orphaned when the branch it
    reviewed is already on main or gone: the train never listed rv branches, so the commits sat until cherry-picked by hand.
    Listed only when the verdict is land (fix and drop never land), the reviewed branch is merged or gone (an unmerged one
    lands with the fixes taken onto it), the branch itself is unmerged and its code commits beyond the reviewed branch are
    not on main. Dropped branches never land."""
    rows, dropped = [], dropped_branches(root)
    tstates = train_states(root)
    skip = config.unowned()
    def repo_rows(repo):
        rp = str(repo)
        if os.path.basename(os.path.realpath(rp)) in skip: return []
        base = base_of(rp)
        if not git(rp, "rev-parse", "--verify", "-q", base): return []
        names = [n for n in landing_state.git_output(rp, "for-each-ref", "--format=%(refname:short)", "refs/heads/lane/rv*")[1].split()
                 if n.startswith(("lane/rv-", "lane/rv2-"))]
        def row(br):
            if br in dropped or tstates.get(br) in ("merged", "empty") or br in lp.landed_set(root): return None
            got = _rv_job(br)
            if not got: return None
            target, vtid, cands = got
            if kept_only and not dropped.intersection(cands): return None
            if landing_state.git_output(rp, "merge-base", "--is-ancestor", br, base)[0] == 0: return None
            parent = next((c for c in cands if landing_state.git_output(rp, "rev-parse", "--verify", "-q", c + "^{commit}")[0] == 0), cands[0])
            gone = landing_state.git_output(rp, "rev-parse", "--verify", "-q", parent + "^{commit}")[0] != 0
            merged_parent = gone or landing_state.git_output(rp, "merge-base", "--is-ancestor", parent, base)[0] == 0
            warning = ""
            if not merged_parent or (gone and dropped.intersection(cands)):
                warning = "review fix needs separating from dropped build"
            elif newest_verdict(vtid, root, out_names) != "land":
                warning = "review fix lacks a land verdict"
            if warning and not kept_only: return None
            if not lp.unlanded_review_fix(rp, br, base): return None
            ahead = landing_state.git_output(rp, "rev-list", "--count", f"{base}..{br}")[1] or "?"
            return (pathlib.Path(rp).name, br, ahead, verdict("rv", vtid, root, out_names), verdict("rv2", vtid, root, out_names),
                    "" if warning else "READY", warning, rp, target)
        if not names: return []
        if len(names) == 1: return [r for r in [row(names[0])] if r]
        ctx = contextvars.copy_context()
        def row_in_pass(br):
            return ctx.copy().run(row, br)
        with concurrent.futures.ThreadPoolExecutor(RV_ROW_WORKERS) as pool:   # each branch's checks are git subprocesses: they wait on the host, not on each other
            return [r for r in pool.map(row_in_pass, names) if r]
    repos = list(repos)
    if len(repos) == 1:
        parts = [repo_rows(repos[0])]
    else:
        ctx = contextvars.copy_context()
        def repo_in_pass(repo):
            return ctx.copy().run(repo_rows, repo)
        with concurrent.futures.ThreadPoolExecutor(min(RV_ROW_WORKERS, len(repos))) as pool:
            parts = list(pool.map(repo_in_pass, repos))
    for part in parts: rows.extend(part)
    return rows
