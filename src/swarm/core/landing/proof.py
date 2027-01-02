"""Proof that a swarm branch really landed.
landed_proof(repo, branch, main) -> (ok, how): the tip must be an ancestor of main AND have independent evidence (a merge
second parent, an ok status row with commits>0, or commits past its reflog creation base). `landed.txt` is never evidence."""
import bisect, collections, contextlib, contextvars, fcntl, fnmatch, functools, hashlib, os, pathlib, re, subprocess, threading, time, uuid

from swarm.core import history, state as _state
from swarm.core import settings
from swarm.core.config import FORGET_REPO, GIT_CACHE, _PASS_GIT_ID as _pass_id_cv, _PASS_GIT_TTL as _pass_ttl_cv
from swarm.core.landing import state as landing_state
from swarm.core.paths import CODE, ROOT   # noqa: F401  (CODE kept for parity with the old flat import)


STATUS_F = history.status_file(ROOT)


def _run(repo, *a):
    return landing_state.git_output(repo, *a, timeout=60, errors="replace")


@functools.lru_cache(maxsize=65536)
def _commit(repo, sha):
    """A full sha that names a commit here; one that does not raises, so it is not cached (it may arrive later)."""
    rc, out = _run(repo, "rev-parse", "--verify", "-q", sha + "^{commit}")
    if rc or out != sha: raise LookupError(sha)
    return out


_ANCESTOR = {}   # (repo, old, tip) -> rc, only definitive answers (0 ancestor, 1 not): an error is retried

_REPLACE_GEN = {}   # git common dir -> the replace-ref generation the sha-keyed caches were read under

def _common_dir(repo):
    """The repo's git common dir without spawning git for a checkout, worktree or bare/common-dir path."""
    p = pathlib.Path(str(repo))
    dot = p / ".git"
    if dot.is_dir(): return os.path.realpath(dot)
    if dot.is_file():
        try:
            line = dot.read_text(errors="replace").splitlines()[0]
            if line.startswith("gitdir:"):
                gd = pathlib.Path(line.split(":", 1)[1].strip())
                if not gd.is_absolute(): gd = p / gd
                try:
                    c = (gd / "commondir").read_text(errors="replace").strip()
                    if c: gd = gd / c
                except OSError: pass
                return os.path.realpath(gd)
        except (OSError, IndexError):
            pass
    if p.is_dir() and ((p / "HEAD").exists() or (p / "refs").is_dir() or (p / "packed-refs").exists()):
        return os.path.realpath(p)
    return _git_common(str(repo))

def _replace_gen_at(gd):
    if not str(gd): return -1
    best, repl = 0, gd / "refs" / "replace"
    if repl.is_dir():
        for p in repl.rglob("*"):
            try: best = max(best, p.stat().st_mtime_ns)
            except OSError: pass
    pr = gd / "packed-refs"
    try:
        if pr.stat().st_size < 1 << 20 and b"refs/replace/" in pr.read_bytes(): best = max(best, pr.stat().st_mtime_ns)
    except OSError: pass
    return best

def _replace_gen(repo):
    """A cheap generation for a repo's replace refs: a `git replace` rewrites ancestry of existing shas, and every
    sha-keyed cache below assumes history is immutable. The loose refs/replace tree and a packed-refs file that
    carries replace refs both count; anything else is 0."""
    try:
        return _replace_gen_at(pathlib.Path(_common_dir(str(repo))))
    except Exception: return -1

def _gen(repo):
    try:
        return _replace_gen_at(pathlib.Path(_common_dir(str(repo))))
    except Exception:
        return -1

def _history_fresh(repo):
    """Drop every sha-keyed cache when this repo's replace refs changed since they were filled."""
    try:
        gd = _common_dir(str(repo))
        g = _replace_gen_at(pathlib.Path(gd)) if gd else -1
        if not gd: gd = str(repo)
    except Exception:
        gd, g = str(repo), -1
    if _REPLACE_GEN.get(gd) != g:
        _REPLACE_GEN[gd] = g
        _ANCESTOR.clear()
        for c in (_merge_parent_maps, _merge_second_parents, _commits_on_result, _commits_on, first_parents, _tree, _short_on,
                  _holds, _read_main_numstats, _copied_result):
            if (clear := getattr(c, "cache_clear", None)): clear()
        GIT_CACHE.clear()

def _git_cached(maxsize):
    """An lru_cache whose lookup first checks whether replace refs changed this repo's history."""
    def deco(fn):
        inner = functools.lru_cache(maxsize=maxsize)(fn)
        @functools.wraps(fn)
        def call(repo, *a, **k):
            _history_fresh(repo)
            return inner(str(repo), *a, **k)
        call.cache_clear = inner.cache_clear
        return call
    return deco

def _ancestor(repo, old, tip):
    """merge-base --is-ancestor over two immutable shas: one git call per pair per process instead of per lookup.
    Only full shas are memoized: a ref (or a short sha) may move or grow ambiguous, and git must re-ask it."""
    _history_fresh(repo)
    key = (str(repo), str(old), str(tip))
    if re.fullmatch(r"[0-9a-f]{40,64}", str(old)) and re.fullmatch(r"[0-9a-f]{40,64}", str(tip)):
        got = _ANCESTOR.get(key)
        if got is not None:
            return got
    rc = _run(repo, "merge-base", "--is-ancestor", old, tip)[0]
    if rc in (0, 1) and re.fullmatch(r"[0-9a-f]{40,64}", str(old)) and re.fullmatch(r"[0-9a-f]{40,64}", str(tip)):
        if len(_ANCESTOR) > 32768: _ANCESTOR.clear()
        _ANCESTOR[key] = rc
    return rc


def _rev(repo, ref):
    got = _pass_rev(repo, ref)
    if got is not _NO_PASS and got is not None:
        return got
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        try: return _commit(str(repo), ref)
        except LookupError: pass
    for x in ((ref,) if ref.startswith("refs/") else (ref, "refs/heads/" + ref)):
        rc, out = _run(repo, "rev-parse", "--verify", "-q", x + "^{commit}")
        if rc == 0 and re.fullmatch(r"[0-9a-f]{40,64}", out):
            return out
    return ""


@_git_cached(maxsize=128)
def _merge_parent_maps(repo, main_sha):
    """({second parent: newest merge}, {any later parent: newest merge}) for one immutable main; None when git cannot answer."""
    rc, out = _run(repo, "rev-list", "--merges", "--parents", main_sha)
    if rc != 0: return None
    second, later = {}, {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            second.setdefault(parts[2], parts[0])
            for tip in parts[2:]: later.setdefault(tip, parts[0])
    return second, later


def _merge_parent_map(repo, main_sha):
    got = _merge_parent_maps(repo, main_sha)
    return None if got is None else got[1]


@_git_cached(maxsize=128)
def _merge_second_parents(repo, main_sha):
    """Second-parent tips of merge commits reachable from one immutable main commit."""
    got = _merge_parent_maps(repo, main_sha)
    return frozenset() if got is None else frozenset(got[0])


def revs(repo, names):
    """{name: full commit sha} for the names that resolve to a commit, in one git call."""
    names = list(dict.fromkeys(n for n in names if re.fullmatch(r"[\w./-]+", n or "")))
    if not names: return {}
    r = landing_state.run_git(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", input="".join(n + "^{commit}\n" for n in names),
                              timeout=120, errors="replace")
    if r is None: return {}
    got = [l for l in r.stdout.splitlines() if re.search(r" (?:commit|missing|ambiguous)$", l)]   # an ambiguous name also lists its candidates
    return {n: l.split()[0] for n, l in zip(names, got) if l.endswith(" commit")} if len(got) == len(names) else {n: s for n in names if (s := _rev(repo, n))}


@_git_cached(maxsize=256)
def _tree(repo, sha):
    return _run(repo, "rev-parse", "--verify", "-q", sha + "^{tree}")[1]


def matches_tree(repo, main, tip, tree):
    """True when merging tip into main gives exactly tree."""
    rc, out = landing_state.merge_tree(repo, main, tip)
    return rc == 0 and bool(out) and out == tree


def same_tree(repo, main, tip):
    """True when merging tip into main would change nothing: main holds the content, whatever its commits are called."""
    return matches_tree(repo, main, tip, _tree(str(repo), _rev(repo, main)))


@_git_cached(maxsize=512)
def _commits_on_result(repo, main_sha):
    rc, out = _run(repo, "rev-list", main_sha)
    return frozenset(out.split()) if rc == 0 else None


@_git_cached(maxsize=512)
def _commits_on(repo, main_sha):
    """Every commit in one immutable main commit's history: one git call for all archived lanes of a repo."""
    return _commits_on_result(repo, main_sha) or frozenset()


@_git_cached(maxsize=256)
def first_parents(repo, main_sha):
    """The commits main itself has been at: a lane archived on one shows its base, or a fast-forward, not a merged tip."""
    return frozenset(_run(repo, "rev-list", "--first-parent", main_sha)[1].split())


_REVERTS = re.compile(r"(?m)^This reverts commit ([0-9a-f]{40})\b")


def reverted(newest_first):
    """The commits a later revert took back out, from (sha, message) pairs; a revert that was itself reverted takes nothing out."""
    return set(reverters(newest_first))


def reverters(newest_first):
    """{commit taken back out: the revert that did it}, in one pass over the same pairs as reverted()."""
    out = {}
    for sha, msg in newest_first:
        if sha not in out:
            for gone in _REVERTS.findall(msg): out.setdefault(gone, sha)
    return out


def _numstats(repo, *revs):
    """Each non-merge commit's (lines added, removed, path) table; None when git cannot answer."""
    rc, out = _run(repo, "log", "--no-merges", "--no-renames", "--numstat", "--format=%x00", *revs)
    return None if rc else [b.strip() for b in out.split("\0") if b.strip()]


def _numstat_digests(repo, *revs):
    """Digests of each non-merge commit's numstat block, streamed from git log; None when git cannot answer.
    A whole-history log can be large; streaming keeps only one commit's block in memory, never the full output."""
    cmd = ["git", "-C", str(repo), "log", "--no-merges", "--no-renames", "--numstat", "--format=%x00", *revs]
    try:
        pr = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, errors="replace")
    except OSError:
        return None
    timer = threading.Timer(60, pr.kill)
    timer.start()
    out, buf = set(), ""
    try:
        while True:
            block = pr.stdout.read(65536)
            if not block: break
            buf += block
            parts = buf.split("\0")
            buf = parts.pop()
            for part in parts:
                part = part.strip()
                if part: out.add(hashlib.sha256(part.encode()).hexdigest())
        part = buf.strip()
        if part: out.add(hashlib.sha256(part.encode()).hexdigest())
    finally:
        timer.cancel()
        try: pr.stdout.close()
        finally: rc = pr.wait()
    return out if rc == 0 else None


_READING = {}   # (repo, main sha): lock; threads that ask together wait for one whole-history read


def _main_numstats(repo, main_sha):
    with _READING.setdefault((repo, main_sha), threading.Lock()): return _read_main_numstats(repo, main_sha)


def _digests(rows):
    return {hashlib.sha256(b.encode() if isinstance(b, str) else b).hexdigest() for b in rows}


def _stats_file(repo):
    key = f"{repo_key(repo)}@{_gen(repo)}"
    return ROOT / "numstats" / (hashlib.sha256(key.encode()).hexdigest()[:32] + ".json")


def _snap_file(repo, main_sha):
    """One snapshot per main tip: a pass whose main has not moved reuses it without any git log."""
    h = hashlib.sha256(repo_key(repo).encode()).hexdigest()[:32]
    return ROOT / "numstats" / f"{h}-{_gen(repo)}-{str(main_sha)[:16]}.json"


def _save_stats(path, main_sha, digests):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        landing_state.json_write(path, {"main": main_sha, "digests": sorted(digests)})
    except OSError: pass


def _save_snap(repo, main_sha, digests):
    try:
        snap = _snap_file(repo, main_sha)
        snap.parent.mkdir(parents=True, exist_ok=True)
        landing_state.json_write(snap, {"main": main_sha, "digests": sorted(digests)})
        keep = sorted((p for p in snap.parent.glob(snap.name.split("-", 1)[0] + "-*.json")
                       if p != snap), key=lambda p: p.stat().st_mtime, reverse=True)[3:]
        for old in keep:
            try: old.unlink()
            except OSError: pass
    except OSError: pass


@_git_cached(maxsize=256)
def _read_main_numstats(repo, main_sha):
    """Digests, not the tables: one drops run holds some 40 mains. A clash only costs the cherry-mark check below."""
    snap = landing_state.json_read(_snap_file(repo, main_sha), {})
    if (isinstance(snap, dict) and snap.get("main") == main_sha and isinstance(snap.get("digests"), list)
            and all(isinstance(x, str) and re.fullmatch(r"[0-9a-f]{64}", x) for x in snap["digests"])):
        return frozenset(snap["digests"])   # same main tip: its history never changed, no git log at all
    path = _stats_file(repo)
    saved = landing_state.json_read(path, {})
    old, seen = (saved.get("main"), saved.get("digests")) if isinstance(saved, dict) else (None, None)
    if (isinstance(old, str) and re.fullmatch(r"[0-9a-f]{40,64}", old) and isinstance(seen, list)
            and all(isinstance(x, str) for x in seen) and _ancestor(repo, old, main_sha) == 0):
        got = _numstat_digests(repo, f"{old}..{main_sha}")
        if got is not None:
            got = set(seen) | got
            _save_stats(path, main_sha, got)
            _save_snap(repo, main_sha, got)
            return frozenset(got)
    got = _numstat_digests(repo, main_sha)
    if got is None: return None
    _save_stats(path, main_sha, got)
    _save_snap(repo, main_sha, got)
    return frozenset(got)


COPED_FILE = "copied_cache.json"   # {repo\ttip\tmain sha: [copied commit, complete]}; immutable shas only, so a moved head is a new key and re-proves
_COPED_KEEP = 8192


@functools.lru_cache(maxsize=16)
def _copied_file_at(path, mtime_ns, size):
    got = landing_state.json_read(pathlib.Path(path), {})
    return got if isinstance(got, dict) else {}


def _copied_cache(root):
    path = pathlib.Path(root) / COPED_FILE
    try:
        st = path.stat(); stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = (-1, 0)
    return path, _copied_file_at(str(path), *stamp)


_COPIED_PENDING = {}
_COPIED_PENDING_LOCK = threading.Lock()
_COPIED_FLUSH_AT = 64


def copied_cache_flush():
    """Write pending copied-proof cache entries, one locked JSON rewrite per root instead of one per proof."""
    global _COPIED_PENDING
    with _COPIED_PENDING_LOCK:
        pending, _COPIED_PENDING = _COPIED_PENDING, {}
    for path_s, entries in pending.items():
        try:
            path = pathlib.Path(path_s)
            with open(path.with_name(path.name + ".lock"), "a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    cur = landing_state.json_read(path, {})
                    cur = cur if isinstance(cur, dict) else {}
                    cur.update(entries)
                    while len(cur) > _COPED_KEEP: cur.pop(next(iter(cur)))
                    landing_state.json_write(path, cur)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
        except OSError:
            pass


def _copied_note(root, key, value):
    try:
        path, got = _copied_cache(root)
        if got.get(key) == value: return
        got[key] = value
        while len(got) > _COPED_KEEP: got.pop(next(iter(got)))
        with _COPIED_PENDING_LOCK:
            _COPIED_PENDING.setdefault(str(path), {})[key] = value
            due = len(_COPIED_PENDING[str(path)]) >= _COPIED_FLUSH_AT
        if due: copied_cache_flush()
    except OSError:
        pass


def _tip_digests(root, repo, tip, main_sha, on_main):
    """Numstat digests of commits main..tip, persisted per (repo, tip) while that tip's old main stays an ancestor of the new one.
    A later main only moves that commit set down, so the stored set stays a sound superset and no per-tip git log runs again."""
    key = "\t".join((repo_key(repo), str(tip), str(_gen(repo))))
    _path, cached = _copied_cache(root)
    ent = cached.get(key)
    if (isinstance(ent, list) and len(ent) == 2 and isinstance(ent[0], str) and isinstance(ent[1], list)
            and all(isinstance(x, str) and re.fullmatch(r"[0-9a-f]{64}", x) for x in ent[1])
            and (ent[0] == main_sha or (on_main is not None and ent[0] in on_main))):
        return frozenset(ent[1])
    mine = _numstat_digests(repo, f"{main_sha}..{tip}")
    if mine is None: return None
    _copied_note(root, key, [main_sha, sorted(mine)])
    return frozenset(mine)


@_git_cached(maxsize=1024)
def _copied_result(repo, tip, main_sha):
    """(copied commit, proof complete): complete is False when git could not answer, so the empty answer is no proof."""
    on_main = _commits_on_result(repo, main_sha)
    if on_main is not None and tip in on_main: return "", True   # main holds the tip itself: nothing was copied
    root = pathlib.Path(ROOT)
    key = "\t".join((repo_key(repo), str(tip), str(main_sha), str(_gen(repo))))
    _path, cached = _copied_cache(root)
    got = cached.get(key)
    if isinstance(got, list) and len(got) == 2 and got[1] is True:
        return str(got[0] or ""), True
    # A copy touches the same files by the same line counts, so one tip commit without such a twin settles it; cherry-mark took seconds per lane.
    mine, theirs = _tip_digests(root, repo, tip, main_sha, on_main), _main_numstats(repo, main_sha)
    if mine is not None and theirs is not None and not theirs.issuperset(mine):
        _copied_note(root, key, ["", True])
        return "", True
    rc, out = _run(repo, "rev-list", "--cherry-mark", "--left-right", "--no-merges", f"{main_sha}...{tip}")
    if rc: return "", False
    if not out or any(l.startswith(">") for l in out.splitlines()): res = "", True
    else: res = next((l[1:] for l in out.splitlines() if l.startswith("=") and _on(repo, l[1:], main_sha)), ""), True
    _copied_note(root, key, [res[0], True])
    return res


def copied(repo, tip, main_sha):
    """Main's newest commit that copies one of tip's when it has a copy of every one (rebased, landed by hand), else ''. Later edits on main do not undo it."""
    return _copied_result(repo, tip, main_sha)[0]


def unlanded_review_fix(repo, branch, main):
    """Check the reviewer's net changes, excluding the build, reports and ports already on main."""
    ref = lane_ref(repo, branch)
    if not ref or not main: return False
    target = re.sub(r"^lane/(?:rv\d*|rvb|hamster-rv|ulrv)-", "", branch).removesuffix("-swarm").removesuffix("-nodiff")
    stem = re.sub(r"(-(?:cont|retry\d*|r\d+|rq))+$", "", target)
    parent = lane_ref(repo, f"lane/{target}-swarm") or (stem != target and lane_ref(repo, f"lane/{stem}-swarm"))
    tip, base = _rev(repo, ref), _rev(repo, main)
    if not tip or not base: return False
    fork = _run(repo, "merge-base", parent or base, tip)[1]
    if not fork or fork == tip: return False
    paths = {f for f in _run(repo, "diff", "--no-renames", "--name-only", "-z", fork, tip)[1].split("\0")
             if f and not landing_state.REPORT_FILE.search(f) and not _state.NOT_CODE.search(f)}
    if not paths or same_tree(repo, base, tip): return False
    ids = landing_state.main_identities(repo, base) or ()
    rc, log = _run(repo, "log", "--no-merges", "--cherry-pick", "--right-only", "--format=%H%x09%at %s",
                   f"{base}...{tip}", "^" + fork)
    if rc: return False
    for line in log.splitlines():
        sha, _, identity = line.partition("\t")
        if tuple(identity.split(" ", 1)) in ids: continue
        changed = _run(repo, "diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", "-z", sha)[1]
        files = paths.intersection(changed.split("\0"))
        if files and _run(repo, "--literal-pathspecs", "diff", "--quiet", base, tip, "--", *files)[0] == 1:
            return True
    return False


def cherry_lines(repo, upstream, head, limit=None):
    """git cherry -v lines comparing head's commits with upstream; [] when git cannot answer."""
    rc, out = _run(repo, "cherry", upstream, head, *([limit] if limit else []))
    return out.splitlines() if rc == 0 else []


def holds(repo, tip, old, main):
    return _holds(str(repo), tip, old, _rev(repo, main))


HOLDS_FILE = "holds_proofs.json"   # {repo\ttip\told: bits}; immutable pair facts, with the main-dependent part left out
_HOLDS_KEEP = 8192
_HA_K, _HA, _HR_K, _HR, _HC_K, _HC = 1, 2, 4, 8, 16, 32


@functools.lru_cache(maxsize=16)
def _holds_file_at(path, mtime_ns, size):
    got = landing_state.json_read(pathlib.Path(path), {})
    return got if isinstance(got, dict) else {}


def _holds_cache(root):
    path = pathlib.Path(root) / HOLDS_FILE
    try:
        st = path.stat(); stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = (-1, 0)
    return path, _holds_file_at(str(path), *stamp)


def _holds_write(path, updates):
    if not updates: return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_name(path.name + ".lock"), "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                got = landing_state.json_read(path, {})
                got = got if isinstance(got, dict) else {}
                for key, bits in updates.items(): got[key] = int(got.get(key, 0)) | bits
                while len(got) > _HOLDS_KEEP: got.pop(next(iter(got)))
                landing_state.json_write(path, got)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError: pass


def _holds_flush(view):
    for path, updates in getattr(view, "holds_pending", {}).items():
        _holds_write(pathlib.Path(path), updates)


def _holds_note(root, key, bits):
    path, got = _holds_cache(root)
    got[key] = int(got.get(key, 0)) | bits
    while len(got) > _HOLDS_KEEP: got.pop(next(iter(got)))
    if (view := _PASS_REFS.get()) is not None:
        pending = getattr(view, "holds_pending", None)
        if pending is None: pending = view.holds_pending = {}
        mine = pending.setdefault(str(path), {})
        mine[key] = int(mine.get(key, 0)) | bits
    else:
        _holds_write(path, {key: bits})


@_git_cached(maxsize=4096)
def _holds(repo, tip, old, main_sha):
    """True when tip is a later state of old's branch: it holds old, a rebased old (author time and subject survive conflicts), or copies of its commits.
    A newer date alone is no proof: the name may have been used again for other work."""
    root = pathlib.Path(ROOT)
    key = "\t".join((repo_key(repo), str(tip), str(old), str(_gen(repo))))
    _path, cached = _holds_cache(root)
    got = int(cached.get(key, 0) or 0)
    if not got & _HA_K:
        rc = _ancestor(repo, old, tip)
        if rc in (0, 1):
            bits = _HA_K | (_HA if rc == 0 else 0)
            _holds_note(root, key, bits)
            got |= bits
    if got & _HA: return True
    if tip not in first_parents(repo, main_sha):
        if not got & _HR_K:
            rc, mine = _run(repo, "log", "-1", "--format=%at %s", old)
            hit, valid = False, rc == 0
            if valid and mine:
                rc2, lines = _run(repo, "log", "--format=%at %s", f"{old}..{tip}")
                valid = rc2 == 0
                hit = valid and mine in lines.splitlines()
            if valid:
                bits = _HR_K | (_HR if hit else 0)
                _holds_note(root, key, bits)
                got |= bits
        if got & _HR: return True
    if not got & _HC_K:
        rc, out = _run(repo, "cherry", tip, old)
        lines = out.splitlines() if rc == 0 else []
        hit = bool(lines) and all(l.startswith("-") for l in lines)
        if rc == 0:
            bits = _HC_K | (_HC if hit else 0)
            _holds_note(root, key, bits)
            got |= bits
    return bool(got & _HC)


def lane_name(ref):
    """The branch name behind a head or an archive ref."""
    b = str(ref).removeprefix("refs/heads/")
    return _SUFFIX.sub("", b.removeprefix(ARCHIVE_REF)) if b.startswith(ARCHIVE_REF) else b


def _tid(branch):
    b = lane_name(branch)
    if b.startswith("lane/") and b.endswith("-swarm"):
        return b[len("lane/"):-len("-swarm")]
    if b.startswith("lane/") and b.endswith("-train"):
        return b[len("lane/"):-len("-train")]
    return ""


@functools.lru_cache(maxsize=32)
def _status_scan(path, mtime_ns, size):
    """(tids with an ok commits>0 row, {job: its ok row's sha}) for one immutable status ledger version."""
    tids, shas = set(), {}
    for r in history.rows(path):
        if r.status != "ok": continue
        if any((m := re.search(r"\bcommits=(\d+)\b", cell)) and int(m[1]) > 0 for cell in r.cells[4:]): tids.add(r.job_id)
        if len(r.cells) > 4 and (m := re.search(r"\bsha=([0-9a-f]{6,})", r.cells[4])): shas[r.job_id] = m[1]
    return frozenset(tids), shas


def _status_proves(status_file, tid):
    if not tid or not status_file: return False
    return tid in status_commits(status_file)


def status_commits(status_file):
    """{job ids whose newest ok status row reports commits>0} as a frozenset."""
    try: st = pathlib.Path(status_file).stat()
    except OSError: return frozenset()
    return _status_scan(str(status_file), st.st_mtime_ns, st.st_size)[0]


def status_shas(status_file):
    """{job: the head its newest ok status row reported}."""
    try: st = pathlib.Path(status_file).stat()
    except OSError: return {}
    return _status_scan(str(status_file), st.st_mtime_ns, st.st_size)[1]


def done_found(rows, status_file):
    """(job, sha, landed) for build rows whose head (or ok commits>0 STATUS sha) is a commit past base."""
    ssha, sok = status_shas(status_file), status_commits(status_file)
    out = []
    for job, head, base, landed in rows:
        sha = head if head else (ssha.get(job, "") if job in sok else "")
        if sha and sha != base: out.append((job, sha, landed))
    return out


@functools.lru_cache(maxsize=256)
def _git_common(repo):
    rc, out = _run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return out if rc == 0 and out else ""


def _creation_base(repo, branch_ref):
    ref = str(branch_ref)
    gitdir = _git_common(str(repo))
    if gitdir and ref.startswith("refs/") and ".." not in ref.split("/") and "\\" not in ref:
        try:
            with open(os.path.join(gitdir, "logs", *ref.split("/")), encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 2 and re.fullmatch(r"[0-9a-f]{40,64}", parts[1]): return parts[1]
                return ""
        except OSError:
            pass
    rc, out = _run(repo, "reflog", "show", "--format=%H", branch_ref)
    return out.splitlines()[-1].strip() if rc == 0 and out.splitlines() else ""


# ---- archived lanes (landing/archive.py): a landed branch moves from refs/heads/lane/X to refs/archive/lane/X
ARCHIVE_REF = "refs/archive/"
LEDGER = "ARCHIVE.tsv"   # ts, repo git dir, branch, sha, archive ref, evidence, landing commit on main ('' = finished, nothing landed), job
_SUFFIX = re.compile(r"-[0-9a-f]{12}$")   # a name already archived at another sha keeps both


def archived(repo, pattern="refs/archive/lane/"):
    """{branch name: (full ref, sha)} of archived lanes; of two under one name the newer commit wins."""
    got = _pass_archived(repo, pattern)
    if got is not None:
        return got
    rc, out = _run(repo, "for-each-ref", "--sort=committerdate", "--format=%(refname)%09%(objectname)", *([pattern] if isinstance(pattern, str) else pattern))
    rows = [l.split("\t") for l in out.splitlines() if "\t" in l] if rc == 0 else []
    return {lane_name(r): (r, s) for r, s in rows}


_NO_PASS = object()
_PASS_REFS = contextvars.ContextVar("swarm_landing_pass_refs", default=None)
_VIEWS = set()


REF_SCAN_PATTERNS = ("refs/heads/", "refs/remotes/", "refs/tags/", "refs/archive/", "refs/swarm-pruned/")


class RefPass:
    """Refs read once per repo (one namespaced for-each-ref each) for the life of one landing pass only."""
    def __init__(self):
        self._refs, self._arch, self._arch_rows = {}, {}, {}
        self._arch_map, self._arch_sorted, self._arch_pos = {}, {}, {}
        self._arch_cache = {}
        self._stale = set()
        self._lock = threading.RLock()
        self.neg_pending, self.repo_keys = {}, {}

    def _key(self, repo):
        """The one object-store key for a checkout, worktree or subdirectory: all of them share this pass's refs read."""
        return repo_key(repo)

    def forget(self, repo, args=None, phase=None, rc=0):
        key = self._key(repo)
        with self._lock:
            if key not in self._refs:
                return
            if phase == "before":
                return
            if args is not None and phase == "after" and rc == 0 and self._apply_write(repo, key, args):
                return
            self._stale.add(key)

    def _apply_write(self, repo, key, args):
        """Apply a write's effect to the loaded refs so a per-branch write never re-lists every ref.
        True when the change is known; False asks for a cheap refresh."""
        toks = [str(x) for x in args]
        if toks and toks[0] == "git": toks = toks[1:]
        i = 0
        while i < len(toks):
            x = toks[i]
            if x in ("-c", "-C", "--git-dir", "--work-tree", "--namespace"): i += 2; continue
            if x.startswith("-"): i += 1; continue
            break
        cmd = toks[i] if i < len(toks) else ""
        rest = toks[i + 1:]
        refs = self._refs.get(key)
        if refs is None: return True
        def set_ref(ref, sha):
            if not ref.startswith("refs/") or ref.startswith(ARCHIVE_REF): return False
            if not re.fullmatch(r"[0-9a-f]{40,64}", sha or ""): return False
            new = dict(refs); new[ref] = (sha, "commit"); self._refs[key] = new
            return True
        def del_ref(ref):
            if ref.startswith(ARCHIVE_REF): return False
            new = dict(refs); new.pop(ref, None); self._refs[key] = new
            return True
        def branch_from(flag_names):
            for j, x in enumerate(rest):
                if x in flag_names:
                    name = rest[j + 1] if j + 1 < len(rest) else ""
                    if not name or name.startswith("-"): return None
                    tail = [t for t in rest[j + 2:] if not t.startswith("-")]
                    return name, (tail[0] if tail else "")
                if x.startswith("--create=") or x.startswith("--force-create="):
                    name = x.split("=", 1)[1]
                    tail = [t for t in rest if not t.startswith("-")]
                    return name, (tail[0] if tail else "")
            return None
        if cmd in ("checkout", "switch"):
            if "--orphan" in rest: return False
            got = branch_from(("-b", "-B", "-c", "-C", "--create", "--force-create"))
            if got is None: return True
            name, start = got
            ref = name if name.startswith("refs/") else "refs/heads/" + name
            if not start: return False
            sha = self.rev(repo, start)
            return bool(sha) and set_ref(ref, sha)
        if cmd == "worktree":
            sub = next((x for x in rest if not x.startswith("-")), "")
            if sub != "add": return True
            got = branch_from(("-b", "-B"))
            if got is None: return True
            name, start = got
            ref = name if name.startswith("refs/") else "refs/heads/" + name
            if not start: return False
            sha = self.rev(repo, start)
            return bool(sha) and set_ref(ref, sha)
        if cmd == "branch":
            if any(x in rest for x in ("-m", "-M", "-c", "-C", "--move", "--copy")): return False
            if any(x in rest for x in ("-d", "-D", "--delete")):
                names = [t for t in rest if not t.startswith("-")]
                if not names: return False
                for n in names:
                    ref = n if n.startswith("refs/") else "refs/heads/" + n
                    if not del_ref(ref): return False
                return True
            return not any(not t.startswith("-") for t in rest)   # bare `git branch` only lists
        if cmd == "update-ref":
            if "--stdin" in rest: return False
            delete = any(x in rest for x in ("-d", "--delete"))
            pos = []
            skip = False
            for x in rest:
                if skip: skip = False; continue
                if x in ("-m", "--message"): skip = True; continue
                if x.startswith("-"): continue
                pos.append(x)
            if not pos: return False
            ref = pos[0]
            if delete: return del_ref(ref)
            return len(pos) > 1 and set_ref(ref, pos[1])
        if cmd in ("merge", "rebase", "cherry-pick", "commit", "reset", "revert", "am", "apply", "rm", "restore", "pull"):
            got = _head_ref_sha(repo)
            if not got: return False
            ref, sha = got
            return set_ref(ref, sha)
        return False

    def repo_refs(self, repo):
        """{ref name: (sha, type)} for one repo, loaded on first use this pass."""
        return self._load(str(repo))

    def _load(self, repo):
        repo = self._key(repo)
        with self._lock:
            if repo in self._refs:
                if repo not in self._stale:
                    return self._refs[repo]
                return self._refresh(repo)
            rc, out = _run(repo, "for-each-ref", "--sort=committerdate", "--format=%(refname)%09%(objectname)%09%(objecttype)", *REF_SCAN_PATTERNS)
            if rc != 0:
                self._refs[repo] = None
                return None
            refs, arch = {}, []
            for line in out.splitlines():
                parts = line.split("\t")
                if len(parts) < 3:
                    continue
                name, sha, typ = parts[0], parts[1], parts[2]
                refs[name] = (sha, typ)
                if name.startswith(ARCHIVE_REF + "lane/"):
                    arch.append((name, sha))
            self._refs[repo] = refs
            self._arch_rows[repo] = arch
            self._arch[repo] = {lane_name(r): (r, s) for r, s in arch}
            self._arch_map[repo] = dict(arch)
            self._arch_sorted[repo] = sorted(self._arch_map[repo])
            self._arch_pos[repo] = {r: i for i, (r, _) in enumerate(arch)}
            return refs

    def _refresh(self, repo):
        """Cheap unordered re-read after a write: no committerdate sort or objecttype over every ref; the
        archive ordering is re-read only when the archive refs themselves changed."""
        rc, out = _run(repo, "for-each-ref", "--format=%(refname)%09%(objectname)", *REF_SCAN_PATTERNS)
        self._stale.discard(repo)
        if rc != 0:
            self._refs[repo] = None
            return None
        old = self._refs.get(repo) or {}
        refs = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            name, sha = parts[0], parts[1]
            typ = old[name][1] if name in old else ("commit" if name.startswith(("refs/heads/", "refs/archive/", "refs/swarm-pruned/", "refs/remotes/")) else "?")
            refs[name] = (sha, typ)
        arch = [(n, s) for n, (s, _t) in refs.items() if n.startswith(ARCHIVE_REF + "lane/")]
        old_arch = self._arch_rows.get(repo, [])
        if sorted(arch) != sorted(old_arch):
            rc2, out2 = _run(repo, "for-each-ref", "--sort=committerdate", "--format=%(refname)%09%(objectname)", ARCHIVE_REF + "lane/")
            if rc2 == 0:
                arch = [tuple(l.split("\t")[:2]) for l in out2.splitlines() if "\t" in l]
            self._arch_cache = {k: v for k, v in self._arch_cache.items() if k[0] != repo}
            self._arch_rows[repo] = arch
            self._arch[repo] = {lane_name(r): (r, s) for r, s in arch}
            self._arch_map[repo] = dict(arch)
            self._arch_sorted[repo] = sorted(self._arch_map[repo])
            self._arch_pos[repo] = {r: i for i, (r, _) in enumerate(arch)}
        self._refs[repo] = refs
        return refs

    def rev(self, repo, ref):
        name = str(ref or "").strip()
        if not name or name.startswith("-"):
            return ""
        if re.fullmatch(r"[0-9a-fA-F]{4,64}", name) or any(c in name for c in "^~:@{}"):
            return None
        if name in ("HEAD", "ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            return None
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", name):
            return None
        refs = self._load(repo)
        if refs is None:
            return None
        cands = [name] if name.startswith("refs/") else (
            name, "refs/" + name, "refs/tags/" + name, "refs/heads/" + name, "refs/remotes/" + name, "refs/remotes/" + name + "/HEAD")
        custom = [name] if name.startswith("refs/") and not any(name.startswith(p) for p in REF_SCAN_PATTERNS) else []
        for c in cands:
            got = refs.get(c)
            if not got:
                continue
            sha, typ = got
            return sha if typ == "commit" else None
        for c in custom:   # an explicit ref outside the landing namespaces keeps its old meaning
            rc, out = _run(repo, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(objecttype)", c)
            row = next((l.split("\t") for l in out.splitlines() if l.startswith(c + "\t")), []) if rc == 0 else []
            if len(row) >= 3:
                sha, typ = row[1], row[2]
                with self._lock:
                    if self._refs.get(self._key(repo)) is refs:
                        new = dict(refs); new[c] = (sha, typ); self._refs[self._key(repo)] = new
                return sha if typ == "commit" else None
        return ""

    def archived(self, repo, pattern):
        repo = self._key(repo)
        if self._load(repo) is None:
            return None
        if pattern == "refs/archive/lane/":
            return dict(self._arch.get(repo, {}))
        pats = [pattern] if isinstance(pattern, str) else list(pattern)
        key = (repo, tuple(pats))
        with self._lock:
            if (cached := self._arch_cache.get(key)) is not None:
                return dict(cached)
            rows, amap, refs = self._arch_rows.get(repo, ()), self._arch_map.get(repo, {}), self._arch_sorted.get(repo, ())
            pos = self._arch_pos.get(repo, {})
            hits = {}

            def add(ref, sha):
                hits[pos.get(ref, 0)] = (ref, sha)
            for p in pats:
                wild = any(c in p for c in "*?[")
                if not wild or (p.endswith("*") and not any(c in p[:-1] for c in "*?[")):
                    prefix = p[:-1] if wild else p
                    i = bisect.bisect_left(refs, prefix)
                    while i < len(refs) and refs[i].startswith(prefix):
                        add(refs[i], amap[refs[i]])
                        i += 1
                    continue
                for ref, sha in rows:
                    if fnmatch.fnmatchcase(ref, p):
                        add(ref, sha)
            got = {lane_name(r): (r, s) for _, (r, s) in sorted(hits.items())}
            self._arch_cache[key] = got
            return dict(got)


def _head_ref_sha(path):
    """(full ref name, sha) of the branch checked out at path, read from its git files with no git process; None when packed/detached."""
    p = pathlib.Path(str(path))
    dot = p / ".git"
    if dot.is_dir(): gd = dot
    elif dot.is_file():
        try: line = dot.read_text(errors="replace").splitlines()[0]
        except (OSError, IndexError): return None
        if not line.startswith("gitdir:"): return None
        gd = pathlib.Path(line.split(":", 1)[1].strip())
        if not gd.is_absolute(): gd = p / gd
    else: return None
    try: head = (gd / "HEAD").read_text(errors="replace").strip()
    except OSError: return None
    if not head.startswith("ref: "): return None
    ref = head[5:].strip()
    common = gd
    try:
        c = (gd / "commondir").read_text(errors="replace").strip()
        if c: common = gd / c
    except OSError: pass
    try: sha = (common / ref).read_text(errors="replace").strip()
    except OSError: return None
    return (ref, sha) if re.fullmatch(r"[0-9a-f]{40,64}", sha) else None


def _pass_rev(repo, ref):
    view = _PASS_REFS.get()
    return _NO_PASS if view is None else view.rev(repo, ref)


def _pass_archived(repo, pattern):
    view = _PASS_REFS.get()
    return None if view is None else view.archived(repo, pattern)


def pass_view():
    """The live landing-pass ref view, or None outside one."""
    return _PASS_REFS.get()


def pass_active():
    return _PASS_REFS.get() is not None


@contextlib.contextmanager
def ref_pass():
    """Read refs once per repo for one pass; the cache is dropped when the outermost pass ends."""
    view = _PASS_REFS.get()
    if view is not None:
        yield view
        return
    view = RefPass()
    token = _PASS_REFS.set(view)
    ttl_tok = _pass_ttl_cv.set(86400.0)
    id_tok = _pass_id_cv.set(uuid.uuid4().hex)
    _VIEWS.add(view)
    try:
        yield view
    finally:
        try:
            _VIEWS.discard(view)
            _neg_flush(view)
            _holds_flush(view)
            copied_cache_flush()
        finally:
            _PASS_REFS.reset(token)
            _pass_ttl_cv.reset(ttl_tok)
            pid = _pass_id_cv.get()
            _pass_id_cv.reset(id_tok)
            for key in [k for k in GIT_CACHE if len(k) > 1 and k[1] == pid]:
                GIT_CACHE.pop(key, None)


def forget_repo(repo, args=None, phase=None, rc=0):
    for view in list(_VIEWS):
        view.forget(repo, args, phase, rc)


FORGET_REPO.append(forget_repo)


def lane_tips(repo):
    """{branch name: (full ref, sha)} for every lane, a head first, else its archive ref."""
    view = _PASS_REFS.get()
    if view is not None and (refs := view._load(repo)) is not None:
        heads = {r: s for r, (s, _typ) in refs.items() if r.startswith("refs/heads/lane/")}
    else:
        rc, out = _run(repo, "for-each-ref", "--format=%(refname)%09%(objectname)", "refs/heads/lane/")
        heads = dict(l.split("\t") for l in out.splitlines() if "\t" in l) if rc == 0 else {}
    return {**archived(repo), **{r.removeprefix("refs/heads/"): (r, s) for r, s in heads.items()}}


def lane_heads(repo):
    """{branch name: sha} for every lane head, from the pass ref view when active."""
    view = _PASS_REFS.get()
    if view is not None and (refs := view.repo_refs(str(repo))) is not None:
        return {r.removeprefix("refs/heads/"): sha for r, (sha, _typ) in refs.items() if r.startswith("refs/heads/lane")}
    rc, out = _run(repo, "for-each-ref", "--format=%(refname:short)%09%(objectname)", "refs/heads/lane")
    return dict(l.split("\t", 1) for l in out.splitlines() if "\t" in l) if rc == 0 else {}


def lane_ref(repo, branch):
    """The one branch resolver: the full ref of the head, else of the archive ref, else ''."""
    name = str(branch).removeprefix("refs/heads/")
    if not name or name.startswith("refs/"):
        return name if name and _rev(repo, name) else ""
    if _rev(repo, "refs/heads/" + name):
        return "refs/heads/" + name
    if not name.startswith("lane/"):
        return ""
    got = archived(repo, (ARCHIVE_REF + name, ARCHIVE_REF + name + "-*")).get(name)
    return got[0] if got else ""


def repo_key(repo):
    """One name for a repo however it was reached (checkout, worktree, subdirectory)."""
    return _repo_key_cached(str(repo))


@functools.lru_cache(maxsize=4096)
def _repo_key_cached(name):
    view = _PASS_REFS.get()
    if view is not None and name in view.repo_keys: return view.repo_keys[name]
    got = ""
    git_path = pathlib.Path(name) / ".git"
    if git_path.is_dir():   # a plain checkout: its .git directory is the object store, no git process needed
        got = os.path.realpath(git_path)
    else:
        try:   # a worktree root names its gitdir in .git; commondir there is the shared object store, no git process needed
            text = git_path.read_text(errors="replace").splitlines()[0]
            if text.startswith("gitdir:"):
                gd = pathlib.Path(text.split(":", 1)[1].strip())
                if not gd.is_absolute(): gd = pathlib.Path(name) / gd
                common = (gd / "commondir").read_text(errors="replace").strip()
                got = os.path.realpath(gd / common if common else gd)
        except (OSError, IndexError):
            pass
    if not got:
        rc, out = _run(name, "rev-parse", "--path-format=absolute", "--git-common-dir")
        got = os.path.realpath(out) if rc == 0 and out else os.path.realpath(name)
    if view is not None:
        view.repo_keys[name] = got
        view.repo_keys.setdefault(got, got)
    return got


def snapshot(repo, main):
    """(main, main sha, {ref short: sha} heads plus archived lanes, merged head names) for one repo; None without a main."""
    msha = _rev(repo, main) if main else ""
    if not msha: return None
    def refs(*a):
        rc, out = _run(repo, "for-each-ref", *a)
        return out.splitlines() if rc == 0 else []
    tips = dict(l.split("\t", 1) for l in refs("--format=%(refname:short)%09%(objectname)", "refs/heads") if "\t" in l)
    tips |= {ARCHIVE_REF + n: s for n, (_ref, s) in archived(repo).items()}
    merged = {l for l in refs("--format=%(refname:short)", "--merged", msha, "refs/heads") if l}
    return main, msha, tips, merged


@functools.lru_cache(maxsize=16)
def _ledger_at(path, mtime_ns, size):
    try:
        lines = pathlib.Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return ()
    return tuple(c[:8] for c in (l.split("\t") for l in lines) if len(c) >= 8)


@functools.lru_cache(maxsize=16)
def _ledger_tips(path, mtime_ns, size):
    """{archived tip: its ledger rows}: landing() asks for one tip at a time, thousands of times a pass."""
    out = collections.defaultdict(list)
    for r in _ledger_at(path, mtime_ns, size): out[r[3]].append(r)
    return dict(out)


@functools.lru_cache(maxsize=16)
def _ledger_branch_tips_at(path, mtime_ns, size):
    """{(repo, lane): its tips with a landing commit in the ledger}, file order kept."""
    out = collections.defaultdict(list)
    for r in _ledger_at(path, mtime_ns, size):
        if r[6]: out[(r[1], r[2])].append(r[3])
    return dict(out)


@functools.lru_cache(maxsize=16)
def _train_at(path, mtime_ns, size):
    """{the lane's own tip: [(merge, repo)]} of the merged train rows, also when a resolver's branch carried the work."""
    try:
        rows = landing_state.train_rows(pathlib.Path(path).parent)
        out = collections.defaultdict(list)
        for v in rows.values():
            if v.get("state") != "merged": continue
            m = re.match(r"resolver output (\S+) landed", str(v.get("note", "")))
            by = rows.get(m[1], {}) if m else v   # the resolver's own row holds the merge
            if not str(by.get("note", "")).startswith("merged") or not by.get("sha"): continue   # only a merge the train made records its commit in sha
            for src in {v.get("src"), *(v.get("res_pair") or [])[:1]} - {None, ""}:
                out[str(src)].append((str(by["sha"]), str(by.get("repo") or v.get("repo") or "")))
        return dict(out)
    except AttributeError:
        return {}


def _cached(fn, path, empty):
    try:
        st = pathlib.Path(path).stat()
    except OSError:
        return empty
    return fn(str(path), st.st_mtime_ns, st.st_size)


def ledger(root):
    return _cached(_ledger_at, pathlib.Path(root) / LEDGER, ())


@_git_cached(maxsize=512)
def _short_on(repo, main_sha):
    """The first 7 digits of every commit on main: STATUS names commits by short sha, and most are not there."""
    return frozenset(c[:7] for c in _commits_on(repo, main_sha))


def _on(repo, sha, main):
    if re.fullmatch(r"[0-9a-f]{40}", main) and (have := _commits_on(str(repo), main)):
        if re.fullmatch(r"[0-9a-f]{40}", sha): return sha in have
        if re.fullmatch(r"[0-9a-f]{7,39}", sha) and sha[:7] not in _short_on(str(repo), main): return False
    return bool(sha) and _ancestor(repo, sha, main) == 0


_NEG_FILE = "not_landed_proofs.json"
_NEG_KEEP = 4096


def _neg_key(repo, branch, tip, main_sha):
    return "\t".join((f"{repo_key(repo)}@{_gen(repo)}", str(branch), str(tip), str(main_sha)))


def _neg_branch(key):
    parts = key.split("\t")
    return tuple(parts[:2]) if len(parts) == 4 else None


class _NegCache(dict):
    """Negative keys plus their branch index, so replacing a moved tip or main does not scan the whole cache."""
    def __init__(self, rows):
        super().__init__(rows or {})
        latest = {}
        for key in self:
            if (branch := _neg_branch(key)) is not None: latest[branch] = key   # file order is oldest first
        for key in list(self):
            if (branch := _neg_branch(key)) is not None and latest.get(branch) != key: super().pop(key, None)
        self.branches = latest


@functools.lru_cache(maxsize=16)
def _neg_at(path, mtime_ns, size):
    got = landing_state.json_read(pathlib.Path(path), {})
    return _NegCache(got if isinstance(got, dict) else {})


def _neg_read(root):
    """The negative-proof map for one immutable file version; entries are added in memory and flushed once per pass."""
    path = pathlib.Path(root) / _NEG_FILE
    try:
        st = path.stat(); stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = (-1, 0)
    return _neg_at(str(path), *stamp)


def _neg_drop(got, key):
    got.pop(key, None)
    if (branch := _neg_branch(key)) is not None and got.branches.get(branch) == key:
        got.branches.pop(branch, None)


def _neg_put(got, key):
    """Add key, dropping older negative proofs of the same branch: a moved main or tip never needs them again."""
    if (branch := _neg_branch(key)) is not None and (old := got.branches.get(branch)) != key:
        if old: _neg_drop(got, old)
    _neg_drop(got, key)
    got[key] = True
    if branch is not None: got.branches[branch] = key
    while len(got) > _NEG_KEEP:
        _neg_drop(got, next(iter(got)))


def _neg_write(path, keys):
    """Replay one pass's additions onto the current file and write it once; concurrent additions are unioned, never subtracted."""
    if not keys: return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path.with_name(path.name + ".lock"), "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                got = landing_state.json_read(path, {})
                got = _NegCache(got if isinstance(got, dict) else {})
                for key in keys: _neg_put(got, key)
                landing_state.json_write(path, got)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError: pass


def _neg_flush(view):
    for path, keys in getattr(view, "neg_pending", {}).items():
        _neg_write(pathlib.Path(path), keys)


def _neg_add(root, key):
    path = pathlib.Path(root) / _NEG_FILE
    got = _neg_read(root)
    if key in got: return
    _neg_put(got, key)
    if (view := _PASS_REFS.get()) is not None:
        view.neg_pending.setdefault(str(path), []).append(key)
    else:
        _neg_write(path, [key])


def landed_trio(root, repo, branch, tip, main):
    """(source branch, source commit, commit on main, evidence) for one proof landing: the ledger or train record first,
    then git proof alone (a merge commit whose second parent is tip, tip itself on main, or main's copy of tip's commits).
    All three come from one call, so a proof landing records them in the same step. A complete not-landed result is
    persisted under (repo, branch, tip, main sha) so later passes with the same tip and main run no git proof; a positive
    or an incomplete git answer is never stored."""
    branch, tip = str(branch or ""), str(tip or "")
    repo = repo_key(repo)   # one object store answers for every worktree, so the immutable-main caches below are shared
    msha = _rev(repo, main) if tip else ""
    key = _neg_key(repo, branch, tip, msha) if msha and tip else ""
    if key and key in _neg_read(root): return branch, tip, "", ""   # a stored not-landed answer: no git proof this pass either
    got, how = landing(root, repo, branch, tip, main)
    complete = True
    if not got and tip and msha:
        have = _commits_on_result(str(repo), msha)   # one rev-list per repo and main replaces a merge-base process per lane
        arc = (0 if tip in have else 1) if have is not None else _ancestor(repo, tip, msha)
        if arc not in (0, 1): complete = False
        elif arc == 0:
            merges = _merge_parent_map(str(repo), msha)
            if merges is None: complete = False
            elif tip in merges: got, how = merges[tip], "merge-parent"
            else: got, how = tip, "on-main"
        if complete and not got:
            c, ok = _copied_result(str(repo), tip, msha)
            if not ok: complete = False
            elif c: got, how = c, "copied"
    if key and complete and not got: _neg_add(root, key)
    return branch, tip, got or "", how


def landing(root, repo, branch, tip, main):
    """(commit on main, evidence) when the archive ledger or a merged train row whose src is exactly tip says tip landed, else ('', '').
    A rebased landing leaves tip off main: the row is what ties the two together."""
    if not tip:
        return "", ""
    main = _rev(repo, main)
    name = lane_name(branch)
    rows = [r for r in _cached(_ledger_tips, pathlib.Path(root) / LEDGER, {}).get(tip, ()) if r[2] == name and r[6] and r[1] == repo_key(repo) and _on(repo, r[6], main)]
    if rows:
        return rows[-1][6], rows[-1][5]
    for sha, where in _cached(_train_at, pathlib.Path(root) / "train.json", {}).get(tip, []):
        if (not where or repo_key(where) == repo_key(repo)) and _on(repo, sha, main):
            return _rev(repo, sha), "train-row"
    return "", ""


def archived_proof(root, repo, name, tip, full, main):
    """(tip, commit on main, evidence) when an archived tip of this lane proves it landed, else ("", "", why).
    full: the commit STATUS names, '' when it names none. A name can be used again: a tip that does not hold full proves nothing.
    Without a record a tip on main counts, unless it is one of main's own commits: then it may be only the base the lane started from."""
    mine = [t for t in _cached(_ledger_branch_tips_at, pathlib.Path(root) / LEDGER, {}).get((repo_key(repo), name), ()) if t != tip]   # archived again since: every landing still counts
    for t in dict.fromkeys(x for x in (tip, *reversed(mine), full) if x):
        got, how = landing(root, repo, name, t, main)
        if not got and _on(repo, t, _rev(repo, main)) and (full and t != full or t == full == tip or t not in first_parents(str(repo), _rev(repo, main))): got, how = t, "archived"   # holds() has the last word when STATUS names the commit
        if not got and (c := copied(str(repo), t, _rev(repo, main))): got, how = c, "copied"
        if got and (not full or t == full or holds(repo, t, full, main)): return t, got, how   # asked last: it costs the most git calls
    return "", "", "archived, not proven"


def archived_job(repo, name, tip, main_sha, status_file):
    """landed_proof of an archived lane whose tip and main are known: archived_proof against the commit STATUS names."""
    sha = status_shas(status_file).get(_tid(name), "")
    full = tip if sha and tip.startswith(sha) else _rev(repo, sha) if sha else ""
    got, _on_main, how = archived_proof(pathlib.Path(status_file).parent, repo, name, tip, full, main_sha)
    return bool(got), how


def archived_landed(root):
    """Branch names the ledger says were archived after landing. A name since reused, its head at another commit, is not one."""
    shas = collections.defaultdict(set)
    for r in ledger(root):
        if r[6]: shas[r[1], r[2]].add(r[3])
    heads = {}
    for repo in {k[0] for k in shas}:
        rc, out = _run(repo, "for-each-ref", "--format=%(refname:short)%09%(objectname)", "refs/heads/")
        heads[repo] = dict(l.split("\t") for l in out.splitlines() if "\t" in l) if rc == 0 else None
    bad = {n for (repo, n), s in shas.items() if heads[repo] is None or (n in heads[repo] and heads[repo][n] not in s)}
    return {n for _repo, n in shas} - bad


def landed_file(root):
    """The one landed ledger path: every reader/writer asks here instead of building the name itself."""
    return pathlib.Path(root) / "landed.txt"


def landed_set(root):
    """Branch names recorded in the landed ledger, whitespace-split; a missing file is the empty set."""
    try:
        return set(landed_file(root).read_text().split())
    except OSError:
        return set()


def landed_add(root, branch, repo=None, main="main", *, tip=None, status_file=None, missing="no repo/main", early=True):
    """Append branch to the landed ledger only after landed_proof (and tip on main when given); log a refused write."""
    if repo is not None and tip and not landing_state.is_ancestor(repo, tip, main):
        return False
    f = landed_file(root)
    if early:
        with landed_lock(root):
            if branch in (f.read_text(errors="replace") if f.exists() else "").split(): return True
    if not repo or not main:
        log_no_landed(root, branch, missing); return False
    token = _PASS_REFS.set(None)   # a landed.txt name is permanent: judge the branch tip as it is now, never a pass snapshot
    ttl_tok = _pass_ttl_cv.set(0.0)
    id_tok = _pass_id_cv.set(None)
    try:
        ok, how = landed_proof(repo, branch, main, status_file=status_file)
    finally:
        _PASS_REFS.reset(token)
        _pass_ttl_cv.reset(ttl_tok)
        _pass_id_cv.reset(id_tok)
    if not ok:
        log_no_landed(root, branch, how); return False
    with landed_lock(root):
        old = f.read_text(errors="replace") if f.exists() else ""
        if branch in old.split(): return True
        with open(f, "a") as fh:
            if old and not old.endswith("\n"): fh.write("\n")
            fh.write(branch + "\n")
    return True


@contextlib.contextmanager
def landed_lock(root):
    """Exclusive lock serializing every landed.txt rewrite/append (stable .landed.lock inode, never replaced)."""
    p = pathlib.Path(root) / ".landed.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with landing_state.hold_lock(p) as f:
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def log_no_landed(root, branch, how):
    """Audit line for a landed.txt write refused for lack of proof (once per branch+reason)."""
    p, needle = pathlib.Path(root) / "LANDED_PROOF.log", f"\t{branch}\tno-change, not landed\t{how}\n"
    try:
        if needle in p.read_text(errors="replace"): return
    except OSError: pass
    try:
        with open(p, "a") as f: f.write(f"{time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())}" + needle)
    except OSError: pass


# ---- done = merged, tested, live where deployed, branch and worktree gone. Counted and reported, never a hold.
DONE_CHECKS = ("merge", "test", "live", "branch", "worktree")
def deployed_live():
    return tuple(filter(None, [settings.get("ops.companion_repo")]))   # plus the swarm's own checkout and any repo with a refs/swarm-live/ ref
TESTED = re.compile(r"(?mi)^Tested:[ \t]*\S.*\bpass[ \t.]*$")
NOT_PASSED = re.compile(r"(?i)\b[1-9]\d* (?:tests? )?(?:failed|failing|failures?|errors?)\b|(?<![\w./=-])(?<!\b0 )(?<!\b0 test )(?<!\b0 tests )failed(?![\w/=-]|\.\w)|(?:\bnot|\bnever|n't)\s+pass")   # a result, not a command's "-k 'not slow'"


def tested(message):
    return any(not NOT_PASSED.search(m[0]) for m in TESTED.finditer(message))


def done_facts(repo, main, root):
    """What done_gaps needs, read once per repo; None when main cannot be read (no gaps are better than false ones)."""
    def out(*a): return _run(repo, *a)[1]
    refs = [(ref, sha) for sha, _, ref in (l.partition(" ") for l in out("for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/", "refs/swarm-live/").splitlines())]
    live = [sha for ref, sha in refs if ref.startswith("refs/swarm-live/")]
    train = landing_state.train_rows(root)
    # one read of main: each commit -> the commit on main's first-parent line that brought it in, and that commit's message
    parents, message = {}, {}
    rc, log = _run(repo, "log", "--format=%H%x00%P%x00%B%x00", main)
    if rc: return None
    fields = log.split("\0")
    for sha, ps, msg in zip(fields[::3], fields[1::3], fields[2::3]):
        sha = sha.strip(); parents[sha] = ps.split(); message[sha] = msg
    line, c = [], _rev(repo, main)
    while c in parents: line.append(c); c = (parents[c] or [""])[0]
    land = {}
    for on_main in reversed(line):
        todo = [on_main]
        while todo:
            if (c := todo.pop()) in parents and c not in land: land[c] = on_main; todo += parents[c]
    return {"repo": str(repo), "main": line[0] if line else main, "root": pathlib.Path(root), "train": train, "live": live[0] if live else "",
            "archived": archived(repo), "parents": parents, "live_has": _reach(repo, parents, live[0]) if live else frozenset(), "code": {},
            "deployed": bool(live) or os.path.basename(repo) in deployed_live() or os.path.realpath(repo) == os.path.realpath(root),
            "land": land, "message": message, "reverted": reverted(message.items()),
            "heads": {ref for ref, _ in refs if ref.startswith("refs/heads/")},
            "checked_out": {l[7:] for l in out("worktree", "list", "--porcelain").splitlines() if l.startswith("branch ")}}


def _reach(repo, parents, sha):
    """Every commit reachable from sha, from main's own history when it is there."""
    if sha not in parents: return frozenset(_run(repo, "rev-list", sha)[1].split())
    seen, todo = set(), [sha]
    while todo:
        c = todo.pop()
        if c not in seen: seen.add(c); todo += parents.get(c, ())
    return frozenset(seen)


def _brings_code(f, land):
    """True when what this landing brought in (all that is not live yet, when no merge commit bounds it) holds code."""
    if land not in f["code"]:
        merge = len(f["parents"][land]) > 1
        # a fast-forward or direct landing has no merge commit: everything not yet live counts, and with no live ref nothing bounds it
        f["code"][land] = not merge and not f["live"] or any(not _state.NOT_CODE.search(x) for x in _run(
            f["repo"], "diff", "--name-only", *([f"{land}^1", land] if merge else [f"{f['live']}...{land}"]))[1].splitlines())
    return f["code"][land]


def done_gaps(f, jobs, tip, branches=(), landed=False, full=None):
    """The DONE_CHECKS this work fails. tip is its commit (or the sha it landed as); unmerged work fails only "merge".
    branches: refs to check besides the jobs' lane branches; landed: the caller proved main holds the content.
    full: tip already resolved to a commit (or ""), so a batched caller spends no rev-parse per job."""
    repo = f["repo"]
    jobs = [j for j in jobs if j]
    names = {f"lane/{j}-swarm" for j in jobs} | {b.removeprefix("refs/heads/") for b in branches if b}
    refs = {"refs/heads/" + n for n in names}
    rows = [f["train"].get(n, {}) for n in sorted(names)]
    if full is None:
        full = tip if tip in f["parents"] else (_rev(repo, tip) or _rev(repo, lane_ref(repo, tip) or tip)) if tip else ""
    land, how = f["land"].get(full), ""
    for n in sorted(names) if full and not land else ():   # a rebased landing: tip is the lane's own commit, main has the train's
        got, how = landing(f["root"], repo, n, full, f["main"])
        if land := f["land"].get(got): break
    for n in () if land or refs & f["heads"] else sorted(names & f["archived"].keys()):   # no live head: what was archived may be this work, rebased
        old, got, how = archived_proof(f["root"], repo, n, f["archived"][n][1], full, f["main"])
        if land := f["land"].get(got): full = old; break
    if not landed and (not land or land in f["reverted"] or full in f["reverted"]):
        return ["merge"]
    gaps = []
    if not (land and (tested(f["message"][land]) or how == "train-row"   # the train only merges what it tested
            # merges from before the trailer: the train only merged what it had tested; "already in main" proves no test
            or any(r.get("state") == "merged" and r.get("src") == full and str(r.get("note", "")).startswith(("merged", "resolver output")) for r in rows))
            or any(full and r.get("tested") == full for r in rows)):
        gaps.append("test")
    if f["deployed"] and land not in f["live_has"] and (not land or _brings_code(f, land)): gaps.append("live")
    if refs & f["heads"]: gaps.append("branch")
    if refs & f["checked_out"] or any((f["root"] / "work" / j).exists() for j in jobs): gaps.append("worktree")
    return gaps


def done_line(all_gaps, unreadable=0):
    """'done X/Y; failing: merge a, ...' for one gap list per finished job."""
    n = collections.Counter(g for gaps in all_gaps for g in gaps)
    return (f"done {sum(not g for g in all_gaps)}/{len(all_gaps)}; failing: " + ", ".join(f"{k} {n[k]}" for k in DONE_CHECKS)
            + (f"; unreadable {unreadable}" if unreadable else ""))


def landed_proof(repo, branch, main, status_file=None):
    """Git/STATUS proof, then the landing records (archive ledger, merged train row) when the tip is not on main.
    branch may name an archived lane: the head is used first, else refs/archive."""
    repo, branch, main = str(repo or ""), str(branch or ""), str(main or "")
    if not repo or not branch or not main: return False, "missing input"
    ref = branch if branch.startswith("refs/") else (lane_ref(repo, branch) or branch)
    if ref.startswith(ARCHIVE_REF):
        main_sha, tip = _rev(repo, main), _rev(repo, ref)
        if not (main_sha and tip): return False, "no-branch" if main_sha else "no-main"
        return archived_job(repo, lane_name(ref), tip, main_sha, status_file or STATUS_F)
    main_sha = _rev(repo, main)
    if not main_sha: return False, "no-main"
    branch_ref = ref if ref.startswith("refs/") else "refs/heads/" + ref
    tip = _rev(repo, branch_ref)
    if not tip: return False, "no-branch"
    if not _on(repo, tip, main_sha): ok, how = False, "not-ancestor"
    else:
        creation = _creation_base(repo, branch_ref)
        if creation and creation == tip: return False, "empty"   # hard rule: a branch that never advanced past creation never landed
        if tip in _merge_second_parents(repo, main_sha): return True, "merge-parent"
        if _status_proves(status_file or STATUS_F, _tid(branch)):
            head = status_shas(status_file or STATUS_F).get(_tid(branch), "")
            full_head = _rev(repo, head) if head else ""
            if not head or not full_head: return True, "status-commits"   # old row without a head git still knows
            if _on(repo, full_head, main_sha) or copied(repo, full_head, main_sha): return True, "status-commits"
            return False, "job-head-not-on-main"
        if creation:
            rc, out = _run(repo, "rev-list", "--count", f"{creation}..{tip}")
            if rc == 0 and out.isdigit() and int(out) > 0: return True, "own-commits"
        ok, how = False, "empty"
    if not (how == "empty" and _creation_base(repo, branch_ref) == tip):
        got, why = landing(pathlib.Path(status_file or STATUS_F).parent, repo, branch, tip, main_sha)
        if got: return True, why
    if how == "not-ancestor" and copied(str(repo), tip, main_sha): return True, "copied"
    return ok, how


_CLAIM_SHA = r"[0-9a-f]{7,40}"
# a "merged/landed" claim in a job's reply or report: "merged <sha>", "merged as <sha>", "merged <branch> as <sha>", "landed:<sha>"
_CLAIM = re.compile(
    r"\b(?:merged|landed)(?:\s+[^\s]+)?\s+(?:as|at|in)\s+(" + _CLAIM_SHA + r")\b"
    r"|\b(?:merged|landed)\s+(" + _CLAIM_SHA + r")\b"
    r"|\b(?:merged|landed):\s*(" + _CLAIM_SHA + r")\b", re.I)
_CLAIM_NEG = re.compile(r"(?i)(?:\b(?:not|never|be|cannot)\b|n['’]t)(?:\s+\w+){0,3}\s+$")


def claim(text):
    """The sha a reply/report says the work merged as; "" when it names none or every claim is negated ("not yet merged at <sha>")."""
    for m in _CLAIM.finditer(text or ""):
        sha = next((g for g in m.groups() if g), "")
        if sha and not _CLAIM_NEG.search(text[:m.start()]):
            return sha.lower()
    return ""


def claim_landed(repo, target, text):
    """("landed", sha) when text's merge claim names a commit on the target branch here, ("unverified", sha) when it names
    one this host does not have on target, ("", "") when it names none. A claim is never proof on its own."""
    sha = claim(text)
    if not sha:
        return "", ""
    full = _rev(repo, sha)
    return ("landed", full) if full and _on(repo, full, target) else ("unverified", sha)
