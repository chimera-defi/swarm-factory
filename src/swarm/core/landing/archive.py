"""Archive lane branches on proven land: refs/heads/lane/X moves to refs/archive/lane/X, never deleted outright.
Proof is per branch (on main and its job finished and not live, or a merged train row whose src is the tip); run by the merge
train after a merge and by the tidy sweep. `python3 -m swarm.core.landing.archive [--root DIR]` is a dry run."""
import logging
import argparse, collections, contextlib, contextvars, functools, logging, os, pathlib, re, select, sqlite3, subprocess, time

from swarm.core import brief, config, derived as _derived, history, settings, task as task_store
from swarm.core import telemetry
from swarm.core.landing import proof as lp, ready, restack as rebase, state as landing_state
from swarm.core.paths import CHAIN, ROOT, fit_id

# Set by swarm.app; each default keeps this module importable and testable on its own.
_ROUTING_LOAD = lambda: {}                                            # routing.load
_REPORT_ONLY = lambda job, text: False                                # routing.report_only
_CHAIN = re.compile(r"$^")                                            # land_share.CHAIN
_APPEND_LANDED = lambda *a, **k: None                                 # branch._append_landed
_REPORT_FILE = re.compile(r"$^")                                      # branch.REPORT_FILE
_TIDY_CHANGES = lambda path: (False, False, None)                     # ops_loop.tidy_changes
_TIDY_REAP = lambda *a, **k: None                                     # ops_loop.tidy_reap
_TIDY_GATHER = lambda root: {"cwds": []}                              # ops_loop.gather
_TIDY_READ = lambda p: ""                                             # ops_loop.read
_TIDY_BUSY = lambda *a, **k: False                                    # ops_loop.tidy_busy
_TIDY_REPOS = lambda root, R: []                                      # wired by swarm.app to clean.tidy_repos
CAP = 40
_UNFINISHED = ("start", "starting", "claimed", "offload", "offloaded", "relaned", "requeued")
_FINISHED = ("dropped", "no-change", "noop", "no_work", "stuck", "landed", "split-done", "skipped", "bad")

_PASS = contextvars.ContextVar("swarm_archive_pass", default=None)   # per-sweep memo: STATUS, live state and verdicts read once


@contextlib.contextmanager
def _pass():
    """One archive pass reads STATUS, the live snapshot and saved verdicts once per root, not once per repo or worktree."""
    if _PASS.get() is not None:
        yield _PASS.get(); return
    token = _PASS.set({})
    try: yield _PASS.get()
    finally: _PASS.reset(token)


def _memo(key, make):
    cache = _PASS.get()
    if cache is not None and key in cache: return cache[key]
    got = make()
    if cache is not None: cache[key] = got
    return got


@contextlib.contextmanager
def _fresh():
    """Move-time checks read live state, not the pass memo: a new job can claim a branch at any time."""
    tok = _PASS.set(None)
    try: yield
    finally: _PASS.reset(tok)


def _git(repo, *a):
    """stdout, or None when git failed (rebase.git answers '' for both)."""
    return landing_state.git_str(repo, *a, timeout=60, errors="replace", failure=None)


# ---- the apply memo: identical read-only git answers repeat inside one repo's archive pass ----
_APPLY_GIT = {}
_APPLY_STABLE = {}
_STABLE_ARGV = (("rev-parse", "--path-format=absolute"), ("rev-parse", "--git-dir"), ("rev-parse", "--absolute-git-dir"),
                ("symbolic-ref",), ("rev-parse", "--show-toplevel"))
_APPLY_GIT_SAVED = {}    # the unwrapped functions, restored when the memo window ends


def _apply_memo_begin():
    _APPLY_GIT.clear()
    _APPLY_STABLE.clear()


def _stable_key(a):
    a = tuple(a or ())
    for p in _STABLE_ARGV:
        p = (p,) if isinstance(p, str) else tuple(p)
        if a[: len(p)] == p: return True
    return False


def _apply_writes(a):
    """True when this argv mutates refs or worktrees; a read-only symbolic-ref --short never does."""
    try:
        from swarm.core.config import git_writes as _gw
        if a:
            if a[0] == "symbolic-ref" and "--short" in a: return False
            if a[0] == "worktree" and "list" in a: return False
        return _gw(a)
    except Exception: return True


_REF_TOKEN = re.compile(r"refs/[\w./-]+")


def _k_touched(k, names, pats):
    """A memo entry answers stale when the write names its ref, shares its pattern, or lists refs wholesale."""
    r = repr(k)
    if any(n in r for n in names): return True
    if any(p in r for p in pats): return True
    if "for-each-ref" not in r: return False
    args = next((x for x in k if isinstance(x, tuple) and x and isinstance(x[0], str)), None) or ()
    for x in args:
        x = str(x)
        if not (x.endswith("/") and x.startswith("refs/")): continue
        if any(n.startswith(x) for n in names) or any(x.startswith(n) for n in names): return True
    return False


def _apply_drop_touched(a, input_text):
    """A write invalidates only the memo entries its refs answer for; unrelated reads stay cached."""
    names = set()
    try:
        for x in list(a) + ([input_text] if isinstance(input_text, str) else []):
            names.update(_REF_TOKEN.findall(str(x)))
    except Exception:
        _APPLY_GIT.clear(); _APPLY_STABLE.clear(); return
    if not names:
        _APPLY_GIT.clear(); _APPLY_STABLE.clear(); return
    pats = {str(x) for x in a if (str(x).endswith("/") or "*" in str(x) or "?" in str(x)) and len(str(x)) > 1}
    for bag in (_APPLY_GIT, _APPLY_STABLE):
        for k in [k for k in bag if _k_touched(k, names, pats)]:
            bag.pop(k, None)


def _apply_memo_wrap():
    """Memo read-only git calls for one repo's archive pass; a write drops only the entries it makes stale."""
    if _APPLY_GIT_SAVED: return
    import sys
    saved = _APPLY_GIT_SAVED
    st = __import__("swarm.core.landing.state", fromlist=["x"])
    orig_out, orig_proc = st.git_output, __import__("swarm.core.config", fromlist=["x"]).git_process
    saved["git_output"] = orig_out
    saved["orig_process"] = orig_proc

    def git_output(repo, *a, **kw):
        key = (str(repo), a, repr(sorted(kw.items())))
        stable = _stable_key(a)
        hit = _APPLY_STABLE.get(key) if stable else _APPLY_GIT.get(key)
        if hit is not None: return hit
        got = orig_out(repo, *a, **kw)
        try:
            if not _apply_writes(a) and got[0] != 124:
                bag = _APPLY_STABLE if stable else _APPLY_GIT
                if len(bag) < 4096: bag[key] = got
        except Exception as exc: logging.getLogger(__name__).debug("apply memo cache failed: %s", type(exc).__name__)
        return got

    def git_process(repo, *a, **kw):
        key = ("p", str(repo), a, repr(sorted(kw.items())))
        stable = _stable_key(a)
        hit = _APPLY_STABLE.get(key) if stable else _APPLY_GIT.get(key)
        if hit is not None: return hit
        bypass = False
        try:
            bypass = kw.get("check") or kw.get("env") is not None or _apply_writes(a)
        except Exception: bypass = True
        if bypass:
            _apply_drop_touched(a, kw.get("input") if kw.get("input") is not None else kw.get("stdin"))
            return orig_proc(repo, *a, **kw)
        got = orig_proc(repo, *a, **kw)
        if got.returncode != 124:
            bag = _APPLY_STABLE if stable else _APPLY_GIT
            if len(bag) < 4096: bag[key] = got
        return got

    for name, mod in list(sys.modules.items()):
        if getattr(mod, "__name__", "").startswith("swarm.") and hasattr(mod, "git_process") and mod.git_process is orig_proc:
            saved.setdefault("mods", []).append((mod, mod.git_process))
            mod.git_process = git_process
    import swarm.core.config as _cfg
    _cfg.git_process = git_process   # the loop above already saved (_cfg, orig_proc) before replacing it
    st.git_output = git_output
    saved["wrapper"] = (git_process, git_output)


def _apply_memo_unwrap():
    saved = _APPLY_GIT_SAVED
    if not saved: return
    gp, gw = saved.get("wrapper", (None, None))
    orig_proc, orig_out = saved.get("orig_process"), saved.get("git_output")
    import sys
    for mod, fn in saved.pop("mods", []):
        try: mod.git_process = fn
        except Exception as exc: logging.getLogger(__name__).debug("apply memo restore failed: %s", type(exc).__name__)
    for name, mod in list(sys.modules.items()):   # a module imported inside the window bound the wrapper: put the original back
        try:
            if gp is not None and getattr(mod, "git_process", None) is gp: mod.git_process = orig_proc
            if gw is not None and getattr(mod, "git_output", None) is gw: mod.git_output = orig_out
        except Exception as exc: logging.getLogger(__name__).debug("apply memo restore failed: %s", type(exc).__name__)
    st = __import__("swarm.core.landing.state", fromlist=["x"])
    if gw is not None and st.git_output is gw: st.git_output = orig_out
    saved.clear()   # every key, so the next wrap is a real wrap again
    _APPLY_GIT.clear()
    _APPLY_STABLE.clear()


def _tidy_scope_repos(root, R):
    """The repos tidy sweeps, so a branch in any of them has the same archive path as in the archive.repos list."""
    try: return _TIDY_REPOS(root, R)
    except Exception: return []


def conf(root, R=None):
    if R is None:
        try: R = _ROUTING_LOAD()
        except (Exception, SystemExit): R = {}
    c = R.get("archive") if isinstance(R, dict) else None
    c = c if isinstance(c, dict) else {}
    # another root (a test, a copy) never inherits the configured repos: the config names live checkouts
    same_root = pathlib.Path(root).resolve() == pathlib.Path(ROOT).resolve()
    more = c.get("repos") if same_root else None   # another root never inherits live configured repos
    repos = [os.path.realpath(os.path.expanduser(str(x))) for x in more or [root]]
    if same_root and isinstance(R, dict):
        for repo in _tidy_scope_repos(root, R):
            if repo not in repos: repos.append(repo)
    return repos, int(c.get("cap", CAP)), set(map(str, settings.get("archive.keep", R)))


def job_of(name):
    return name[len("lane/"):-len("-swarm")] if name.startswith("lane/") and name.endswith("-swarm") else ""


family = landing_state.branch_family


def _branch_keys(name):
    full = name.removeprefix("lane/")
    short = full.removesuffix("-swarm").removesuffix("-train").removesuffix("-rs")
    return full, short, family(full)


def _train_state(root, name, sha):
    """The train row's last state for a -train copy: row key, candidate or the tip it was cut from."""
    for k, v in _train_rows(root).items():
        if k == name or v.get("candidate") == name or v.get("src") == sha: return str(v.get("state") or "")
    return ""


@functools.lru_cache(maxsize=8192)
def _brief_names(path, mtime_ns, size):
    """Job and branch names one brief mentions, also inside a range (X..HEAD) or a file name (done/X.md, out/X.lane.log)."""
    p, out = pathlib.Path(path), set()
    for tok in [p.stem, *re.findall(r"[\w.-]+", p.read_text(errors="replace"))]:
        for part in re.split(r"\.{2,}", tok):
            bits = part.strip(".").split(".")
            for i in range(len(bits)):
                t = ".".join(bits[:i + 1])
                while t and t not in out:
                    out.add(t)
                    t = landing_state._COPY_PREFIX.sub("", _CHAIN.sub("", t.removesuffix("-swarm")))
    return frozenset(out)


def named(root):
    """Every job or branch a waiting brief names: an rv, rb or cont brief may need its parent's ref."""
    root = pathlib.Path(root)
    def read():
        out = set()
        queued = [d for d in root.glob("queue*") if d.name not in ("queue-merged", "queue-rejected")]
        queued += [*root.glob("parked*")]
        for d in [*queued, root / "taken", root / "held", *queued]:   # a brief is claimed or requeued while we read
            for f in d.glob("*.md") if d.is_dir() else []:
                try:
                    st = f.stat()
                    out |= _brief_names(str(f), st.st_mtime_ns, st.st_size)
                except OSError: continue
        return out
    return _memo(("named", str(root)), read)


_STATUS_FOLDS = {}   # history's append-only ledger cache, folded into the archive final/last maps


def _fold_status_maps(acc, text):
    finals, last = acc
    for line in text.splitlines():
        r = history._line(line)
        if r is None or r.job_id == "-": continue
        word = last[r.job_id] = r.status.split(" ")[0]
        kind = history.report_outcome(r.cells)
        if kind == "ok": finals[r.job_id] = "ok"
        elif kind == "fail" or word in _FINISHED: finals[r.job_id] = "end"
        elif kind in ("requeue", "stop") or word in _UNFINISHED: finals[r.job_id] = False


@functools.lru_cache(maxsize=64)
def _status_scan(path, mtime_ns, size):
    """({job: "ok" or "end" when its status ends finished}, {job: last status word}) for one immutable STATUS file version.
    The shared append-only ledger reader folds only new lines when STATUS grows under us; a rewrite starts over."""
    with history._LOCK:
        val, torn = history._advance(path, _STATUS_FOLDS, lambda: ({}, {}), _fold_status_maps)
        finals, last = dict(val[0]), dict(val[1])
        _fold_status_maps((finals, last), torn)
    return finals, last


def _status_maps(root):
    """({job: "ok" or "end" when its status ends finished}, {job: last status word})."""
    def read():
        p = history.status_file(root)
        try: st = pathlib.Path(p).stat()
        except OSError: return {}, {}
        finals, last = _status_scan(str(p), st.st_mtime_ns, st.st_size)
        return dict(finals), dict(last)
    return _memo(("status", str(root)), read)


def train_open(root):
    """Branches an unfinished train row still needs: its own, its candidate and its resolver's output."""
    def read():
        out = set()
        for br, v in _train_rows(root).items():
            if v.get("state") in ("merged", "empty", "dropped", "gone", "", None): continue
            out.update(x for x in (br, v.get("candidate"), v.get("parent")) if x)
            if v.get("res_id"): out.update((f"lane/{v['res_id']}-swarm", f"lane/{rebase.tid(br)}-rs"))
        return out
    return _memo(("train-open", str(root)), read)


_TRAIN_ROWS = {}   # path -> (stat key, rows): train.json is megabytes; freshness is its stat, not a fresh JSON parse per branch


def _train_rows(root):
    """train.json rows, re-parsed when the file's stat changes; archive only reads the rows."""
    path = pathlib.Path(root) / "train.json"
    try: key = (path.stat().st_mtime_ns, path.stat().st_size)
    except OSError: return {}
    ent = _TRAIN_ROWS.get(str(path))
    if ent and ent[0] == key: return ent[1]
    rows = landing_state.train_rows(root)
    if len(_TRAIN_ROWS) >= 32: _TRAIN_ROWS.pop(next(iter(_TRAIN_ROWS)))
    _TRAIN_ROWS[str(path)] = (key, rows)
    return rows


checked_out = landing_state.checked_out


def _live(root):
    """gather_live plus taken briefs, read once per pass: each checked-out tree asked for the same snapshot."""
    def read():
        taken = [p for p in (pathlib.Path(root) / "taken").glob("*.md")]
        return {**_TIDY_GATHER(root), "stems": [p.stem for p in taken], "texts": [_TIDY_READ(p) for p in taken]}
    return _memo(("live", str(root)), read)


def _busy(path, is_main, root):
    """The busy check reads live state: a brief taken while we plan must still stop the archive."""
    with _fresh(): return _worktree_skip(path, is_main, root)


def _worktree_skip(path, is_main, root):
    if is_main or not os.path.isdir(path): return "checked-out"
    gitdir = _git(path, "rev-parse", "--absolute-git-dir") or ""
    if any(os.path.exists(os.path.join(gitdir, f)) for f in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")): return "busy"
    bad, ignored, _ = _TIDY_CHANGES(path)
    if bad: return "dirty"
    c = _live(root)
    if os.path.realpath(path) in {os.path.realpath(x) for x in c["cwds"]} or _TIDY_BUSY(pathlib.Path(path), c): return "busy"
    return "ignored-files" if ignored else ""   # the tidy sweep archives those before it removes the tree


def _dropped_map(root):
    """{branch or job: why} from dropped.tsv rows, last row wins."""
    return {c[0].strip(): c[1].strip() for c in landing_state.tsv_rows(pathlib.Path(root) / "dropped.tsv")
            if len(c) > 1 and c[0].strip() and c[0].strip() != "-"}


def _non_code(path):
    """A doc, report or log path: a branch that changes only these carries no code."""
    return bool(re.match(r"(?:^|/)(?:docs|reports|out)/", path) or re.search(r"\.(?:md|tsv)$", path, re.I) or _REPORT_FILE.search(path))


_REVIEW_JOB = re.compile(r"^(?:rv\d*|rvb(?!-land-)|hamster-rv|ulrv)-")


def _verdict_saved(root, job):
    """True when a finished review job's land/drop verdict is in out/ logs or reports/."""
    root = pathlib.Path(root)
    def read():
        if any(job.startswith(pref + "-") and ready.verdict(pref, job[len(pref) + 1:], root) != "none" for pref in ("rv", "rv2")):
            return True
        if (root / "reports" / f"{job}.md").exists(): return True
        for p in (root / "out").glob(f"{job}*.log"):
            if p.name.endswith(".box.log"): continue
            try: text = p.read_text(errors="replace")
            except OSError: continue
            if ready.RX.search(text) and ready.parse_verdict(text): return True
        return False
    return _memo(("verdict", str(root), job), read)


def _report_only(root, job, files):
    if "DUE.tsv" in files or set(settings.get("archive.ledger_files")) & set(files): return False   # a ledger edit has to land, not be archived
    if files: return all(_non_code(f) for f in files)
    return bool(_REPORT_ONLY(job, landing_state.brief_text(root, job, dirs=("done", "queue-merged", "queue", "taken", "queue-parked"))))


_REPO_COMMON = {}


def _repo_common(repo):
    """The git dir's parent name, read once per repo: every copy-source guess asks for it."""
    key = str(repo)
    if key in _REPO_COMMON: return _REPO_COMMON[key]
    common = lp._run(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")[1]
    name = os.path.basename(os.path.dirname(common)) if common else ""
    if name:
        if len(_REPO_COMMON) >= 256: _REPO_COMMON.pop(next(iter(_REPO_COMMON)))
        _REPO_COMMON[key] = name
    return name


def _copy_source(name, repo, known, norm=None):
    """The source branch a -train/-rs/rv/rb-/res- copy was made from, else ''. known: every branch name ever seen here."""
    stem = name.removeprefix("lane/")
    stem = stem[:-len("-swarm")] if stem.endswith("-swarm") else stem
    base = next((stem[:-len(s)] for s in ("-train", "-rs") if stem.endswith(s)), "")
    if not base and (m := re.match(r"^(.+)-train(?:-[0-9a-f]{6,40})?$", stem)): base = m.group(1)
    extra = []
    if m := re.match(r"^(?:rv\d*|rvb|hamster-rv|ulrv)-(.+)$", stem):
        extra = [m.group(1)]
    cands = [*([base] if base else []), *extra]
    names = {os.path.basename(os.path.realpath(str(repo).rstrip("/")))}
    common = _repo_common(repo)
    if common: names.add(common)
    for x0 in list(cands) + [stem]:
        m = re.match(r"^(?:(?:rbb|rb|resb|res))-(.+)$", x0)
        if not m: continue
        rest = re.sub(r"-r\d+$", "", m[1])
        for x in (rest, re.sub(r"-\d+$", "", rest)):
            for y in [x, *(x[len(rn) + 1:] for rn in sorted(names, key=len, reverse=True) if rn and x.startswith(rn + "-"))]:
                for z in (y,) if y == x else (y, re.sub(r"-\d+$", "", y)):
                    if z and z not in cands: cands.append(z)
    for c in cands:
        if f"lane/{c}-swarm" in known: return f"lane/{c}-swarm"
    if norm is None:
        norm = {landing_state.norm_tid(x[len("lane/") : -len("-swarm")]): x for x in known
                if x.startswith("lane/") and x.endswith("-swarm")}
    for c in cands:
        if b := norm.get(landing_state.norm_tid(c)): return b
    return f"lane/{cands[0]}-swarm" if cands else ""


def _source_state(root, repo, main, src, dropped, last, key):
    """('landed'|'dropped', evidence) for a copy's source branch, else ('', '')."""
    from_main = history.status_file(root)
    for k in (src, src.removeprefix("lane/"), src.removeprefix("lane/").removesuffix("-swarm")):
        if k in dropped: return "dropped", dropped[k] or "dropped.tsv"
    job = job_of(src)
    if job and last.get(job) == "dropped": return "dropped", "status dropped"
    v = _train_rows(root).get(src) or {}
    if v.get("state") in ("dropped", "empty"): return "dropped", f"train {v['state']}"
    ok, how = lp.landed_proof(repo, src, main, status_file=from_main)
    if ok: return "landed", how
    name = src.removeprefix("lane/")
    for r in lp.ledger(root):
        if r[1] == key and r[2] == name and r[6] and lp._on(repo, r[6], main): return "landed", r[5] or "ledger"
    if src in lp.archived(repo) and not lp._rev(repo, "refs/heads/" + src):
        reason = next((r[5] for r in reversed(lp.ledger(root)) if r[1] == key and r[2] == src and str(r[5] or "").strip()), "")
        return "archived", reason
    return "", ""


def plan(root, repo, trains=True, keep=(), only=None, lists=None):
    """Plan one repo as a cached pass when called on its own; a sweep keeps one pass across all repos."""
    with _pass(), lp.ref_pass(): return _plan(root, repo, trains, keep, only, lists)


def _plan(root, repo, trains=True, keep=(), only=None, lists=None):
    """(items, skip counts). Reads only. only: look at these branch names and no others. An item: repo, name, sha, how, landing ('' = finished, nothing landed), job.
    Also retires, with reason and no landing claimed, a finished dropped branch, a finished review/report-only branch with no code once its verdict is saved,
    and a -train/-rs/rv/rb-/res- copy whose source landed, dropped or archived. Reviewer code in an rv copy that is not on main goes to
    lists['review_code'] as branch<TAB>sha; an already archived source's copy is then archived once its verdict is saved, otherwise kept."""
    root, items, skips = pathlib.Path(root), [], collections.Counter()
    main = rebase.default_branch(repo)
    all_heads = dict(l.split(" ") for l in (_git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/lane/") or "").splitlines())
    heads = {n: s for n, s in all_heads.items() if only is None or n in only}
    if not main or not heads: return items, skips
    merged = set((_git(repo, "for-each-ref", f"--merged={main}", "--format=%(refname:short)", "refs/heads/lane/") or "").split())
    names, held, out = named(root), train_open(root), checked_out(repo)
    done, last = _status_maps(root)
    taken = set((_git(repo, "for-each-ref", "--format=%(refname)", lp.ARCHIVE_REF) or "").split())
    dropped, key = _dropped_map(root), lp.repo_key(repo)
    known = set(all_heads) | set(lp.archived(repo)) | {r[2] for r in lp.ledger(root)} | set(dropped) | {f"lane/{j}-swarm" for j in last}
    copy_norm = {landing_state.norm_tid(x[len("lane/") : -len("-swarm")]): x for x in known
                 if x.startswith("lane/") and x.endswith("-swarm")}
    for name, sha in sorted(heads.items()):
        job = job_of(name)
        trained = lp.landing(root, repo, name, sha, main)[0]
        landed = name in merged or bool(trained)
        how_item, copy_item = "", False
        if not landed:
            keys = (name, f"lane/{job}-swarm", job) if job else (name,)
            why = next((dropped[k] for k in keys if k in dropped), None)
            finished = bool(done.get(job)) if job else True
            if why is not None and finished:
                how_item = "dropped: " + why if why else "dropped"
            else:
                src = _copy_source(name, repo, known, copy_norm)
                state, evidence = _source_state(root, repo, main, src, dropped, last, key) if src else ("", "")
                if state:
                    src_archived = src in lp.archived(repo) and not lp._rev(repo, "refs/heads/" + src)
                    if job and _REVIEW_JOB.match(job) and lp.unlanded_review_fix(repo, name, main):
                        if lists is not None: lists.setdefault("review_code", []).append(f"{name}\t{sha}")
                        if not src_archived or not _verdict_saved(root, job):
                            skips["review-code"] += 1; continue
                    how_item, copy_item = f"copy of {state} source {src}" + (f" ({evidence})" if evidence else ""), True
                elif finished:
                    diff_out = _git(repo, "diff", "--no-renames", "--name-only", f"{main}...{sha}")
                    if diff_out is None:
                        skips["git-error"] += 1; continue
                    files = [f for f in diff_out.splitlines() if f]
                    if not files: how_item = "empty, no code"
                    elif job and _REVIEW_JOB.match(job):
                        if any(not _non_code(f) for f in files):
                            if lists is not None: lists.setdefault("review_code", []).append(f"{name}\t{sha}")
                            skips["review-code"] += 1; continue
                        if _verdict_saved(root, job): how_item = "review, no code (verdict saved)"
                    elif _report_only(root, job, files): how_item = "report-only, no code"
            if not how_item: skips["unproven"] += 1; continue
        full, short, fam = _branch_keys(name)
        keys = {full, short, fam}
        if short in keep or _CHAIN.sub("", short) in keep or keys & set(keep): skips["protected"] += 1; continue
        if keys & names: skips["named-by-brief"] += 1; continue
        if name in held and not copy_item: skips["train-open"] += 1; continue
        parts = (lp.ARCHIVE_REF + name).split("/")   # a ref at a parent path: nothing can be created below it
        if any("/".join(parts[:i]) in taken for i in range(2, len(parts))): skips["archive-conflict"] += 1; continue
        if (not trained or not landed) and name.endswith("-train"):
            if not trains: skips["train-running"] += 1; continue
        elif not landed and not copy_item:
            if job and not done.get(job): skips["not-final"] += 1; continue
            if not job: skips["no-job"] += 1; continue
        elif landed and not trained and not name.endswith("-train"):
            if not job:
                ok0, how0 = lp.landed_proof(repo, name, main, status_file=history.status_file(root))
                if not ok0 and how0 != "empty": skips["no-job"] += 1; continue
            elif not done.get(job): skips["not-final"] += 1; continue
        if name in out and (why := _busy(*out[name], root)): skips[why] += 1; continue
        if landed:
            ok, how = lp.landed_proof(repo, name, main, status_file=history.status_file(root))
            land = (trained or sha) if ok else ""
            how_item = how if ok else f"finished, nothing landed ({how})"
        else:
            land = ""
        item = {"repo": repo, "name": name, "sha": sha, "how": how_item, "landing": land, "job": job, "trained": bool(trained), "keep": keep}
        if copy_item: item["copy"] = True
        items.append(item)
    return items, skips


class _CatRefs:
    """One persistent cat-file reader for fresh ref answers during apply: same reads, no fork per branch."""
    def __init__(self, repo):
        self.repo, self.pr = str(repo), None
        try:
            self.pr = subprocess.Popen(["git", "-C", self.repo, "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError: pass

    def close(self):
        pr, self.pr = self.pr, None
        if not pr: return
        try:
            if pr.stdin: pr.stdin.close()
        except OSError: pass
        try: pr.wait(timeout=2)
        except subprocess.TimeoutExpired: pr.kill(); pr.wait()

    def rev(self, ref):
        """The commit ref names now, or ''; falls back to the ordinary one-shot git read when the pipe breaks."""
        pr = self.pr
        name = str(ref or "")
        if not pr or not pr.stdin or not pr.stdout or "\n" in name or "\r" in name:
            return lp._rev(self.repo, ref)
        try:
            pr.stdin.write((name + "^{commit}\n").encode())
            pr.stdin.flush()
            ready, _, _ = select.select([pr.stdout], [], [], 60)
            if not ready: raise TimeoutError("cat-file batch-check")
            line = pr.stdout.readline().decode(errors="replace").strip()
        except (OSError, ValueError, TimeoutError):
            self.close()
            return lp._rev(self.repo, ref)
        parts = line.split()
        return parts[0] if len(parts) >= 2 and parts[1] == "commit" and re.fullmatch(r"[0-9a-f]{40,64}", parts[0]) else ""


def _ref_dirs(refs):
    """Every proper parent of a ref: a target in this set is a directory and cannot also be a ref."""
    out = set()
    for ref in refs:
        parts = str(ref).split("/")
        for i in range(1, len(parts)): out.add("/".join(parts[:i]))
    return out


class _ApplyView:
    """The ref state apply mutates: one lane-head and archive-ref listing per repo, updated by each successful move."""
    def __init__(self, repo):
        self.repo, self.cat = str(repo), _CatRefs(repo)
        self.heads = dict(l.split(" ", 1) for l in (_git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/lane/") or "").splitlines())
        self.arch_refs = set((_git(repo, "for-each-ref", "--format=%(refname)", lp.ARCHIVE_REF + "lane/") or "").split())
        self.arch_dir = _ref_dirs(self.arch_refs)

    def close(self): self.cat.close()

    def rev(self, ref): return self.cat.rev(ref)

    def moved(self, name, ref):
        self.heads.pop(name, None)
        self.arch_refs.add(ref)
        parts = ref.split("/")
        for i in range(1, len(parts)): self.arch_dir.add("/".join(parts[:i]))

    def archived_names(self):
        return {lp.lane_name(r) for r in self.arch_refs}


_APPLY_VIEW = contextvars.ContextVar("swarm_archive_apply_view", default=None)


def _live_rev(repo, ref):
    view = _APPLY_VIEW.get()
    return view.rev(ref) if view is not None and view.repo == str(repo) else lp._rev(repo, ref)


def _lane_heads(repo):
    view = _APPLY_VIEW.get()
    if view is not None and view.repo == str(repo): return list(view.heads.items())
    return [l.split(" ", 1) for l in (_git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/lane/") or "").splitlines()]


def _archived_names(repo):
    view = _APPLY_VIEW.get()
    return view.archived_names() if view is not None and view.repo == str(repo) else set(lp.archived(repo))


def _archive_dir_taken(repo, ref):
    view = _APPLY_VIEW.get()
    if view is not None and view.repo == str(repo): return ref in view.arch_dir
    return bool(_git(repo, "for-each-ref", "--count=1", "--format=x", ref + "/"))


def _target(repo, item):
    """(archive ref, its current sha or ''): an archive ref at another sha is never overwritten."""
    ref = lp.ARCHIVE_REF + item["name"]
    have = _live_rev(repo, ref)
    if (have and have != item["sha"]) or _archive_dir_taken(repo, ref):   # taken, or a directory
        ref += "-" + item["sha"][:12]
        have = _live_rev(repo, ref)
    return ref, have


def _record(root, item, ref):
    """the landed ledger first, then one ledger row per (ref, sha): both outlive the reflog this deletes."""
    if item["landing"] and not item["name"].endswith("-train"):
        _APPEND_LANDED(root, item["name"], item["repo"], None, rebase.default_branch(item["repo"]))
    _record_ref(root, item, ref)


_LEDGER_INDEX = {}   # archive ledger path -> (stat key, membership tuples, branch names); own appends update it in place


def _ledger_index(root):
    """Membership and branch-name indexes of ARCHIVE.tsv, re-read only when an outside write changes the file."""
    path = pathlib.Path(root) / lp.LEDGER
    try: key = (path.stat().st_mtime_ns, path.stat().st_size)
    except OSError: key = (0, 0)
    ent = _LEDGER_INDEX.get(str(path))
    if ent and ent[0] == key: return ent
    rows = lp.ledger(root)
    members = {(r[1], r[2], r[3], r[4], r[6]) for r in rows}
    names = {r[2] for r in rows}
    ent = (key, members, names)
    if len(_LEDGER_INDEX) >= 32: _LEDGER_INDEX.pop(next(iter(_LEDGER_INDEX)))
    _LEDGER_INDEX[str(path)] = ent
    return ent


def _ledger_note_own_append(root, item, ref, ent):
    """The row this process just wrote is already indexed; do not reparse the whole append-only ledger for it."""
    path = pathlib.Path(root) / lp.LEDGER
    ent[1].add((lp.repo_key(item["repo"]), item["name"], item["sha"], ref, item["landing"]))
    ent[2].add(item["name"])
    try: key = (path.stat().st_mtime_ns, path.stat().st_size)
    except OSError: key = (0, 0)
    _LEDGER_INDEX[str(path)] = (key, ent[1], ent[2])


def _record_ref(root, item, ref):
    key = lp.repo_key(item["repo"])
    ent = _ledger_index(root)
    if (key, item["name"], item["sha"], ref, item["landing"]) not in ent[1]:
        with open(root / lp.LEDGER, "a") as f:
            f.write("\t".join((time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), key, item["name"], item["sha"],
                                ref, item["how"], item["landing"], item["job"] or "-")) + "\n")
        _ledger_note_own_append(root, item, ref, ent)


def _job_of_branch(name):
    """The job tid a -rs copy belongs to (its resolver job); other branches keep job_of's answer."""
    other = job_of(name)
    if other or not name.endswith("-rs"): return other
    return name.removeprefix("lane/")[: -len("-rs")]


def _review_of_job(name, job):
    """True for an rv/rvb review copy of job's base (rv-<base>-swarm and friends)."""
    n = str(name).removeprefix("lane/")
    for suf in ("-swarm", "-train", "-rs"):
        if n.endswith(suf): n = n[: -len(suf)]
    m = re.match(r"^(?:rv\d*|rvb|hamster-rv|ulrv)-(.+)$", n)
    if not m: return False
    return m.group(1) == job


def _review_report(root, name, sha):
    """Record a reviewer branch whose own code is not on main: branch and sha in ARCHIVE.log."""
    try:
        with open(pathlib.Path(root) / "ARCHIVE.log", "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())} review-code\t{name}\t{sha}\n")
    except OSError: pass


def mark_siblings(root, item):
    """The rest of a landed or dropped job's family is recorded superseded and archived in the same step: build, rv/rvb, rb/res,
    -cont/-again and -train copies. Each one is proved (its landing, a recorded train state, or the supersede written here),
    never taken by name; a waiting brief, a checkout, dirty work or archive.keep leaves it alone. Returns the names archived."""
    with _fresh():
        return _mark_siblings(root, item)


def _mark_siblings(root, item):
    root, repo, job, src = pathlib.Path(root), item["repo"], item["job"], item["sha"]
    if not job: return []
    landed = bool(item.get("landing"))
    if not landed and not str(item.get("how") or "").startswith("dropped"): return []
    fam = family(job)
    heads = _lane_heads(repo)
    famsibs = set(landing_state.sibling_branches([h for h, _ in heads], job))
    done0 = _status_maps(root)[0]
    known = {n for n, _ in heads} | _archived_names(repo) | set(_ledger_index(root)[2]) | set(ready.dropped_branches(root))
    fam_norm = {landing_state.norm_tid(x[len("lane/") : -len("-swarm")]): x for x in known
                if x.startswith("lane/") and x.endswith("-swarm")}
    kin = []
    for n, s in heads:
        if n == item["name"]: continue
        if n in famsibs or _copy_source(n, repo, known, fam_norm) == item["name"] or _review_of_job(n, job): kin.append((n, s))
    if not kin: return []
    main, names, done, dropped = rebase.default_branch(repo), named(root), done0, ready.dropped_branches(root)
    checked, keep, out = checked_out(repo), item.get("keep") or (), []
    closed = item["landing"] or src   # a dropped target closes its copies against its own tip
    waiting = train_open(root) | landing_state.ready_set(root)   # still on their way to main; so is an ok attempt, which the train takes unreviewed
    for name, sha in kin:
        other, short = _job_of_branch(name), name.removeprefix("lane/").removesuffix("-swarm").removesuffix("-train")
        if name in dropped or name in waiting or name in checked and _worktree_skip(*checked[name], root): continue
        if {name, short, *filter(None, (other, fam))} & names: continue
        if short in keep or _CHAIN.sub("", short) in keep or fam in keep: continue
        k = kind(name)
        if other:
            state = done.get(other)
            if state is False or state is None: continue
            if k == "review":
                if state == "ok" and not _verdict_saved(root, other): continue   # an ok review closes only with its verdict saved
            elif state == "ok" and (not landing_state._COPY_PREFIX.match(str(name).removeprefix("lane/")) or _git(repo, "merge-base", "--is-ancestor", sha, closed) is None): continue
        elif name.endswith("-train"):
            if not (_train_state(root, name, sha) in ("empty", "dropped", "gone")
                    or _git(repo, "merge-base", "--is-ancestor", sha, src) is not None): continue
        elif _copy_source(name, repo, known, fam_norm) != item["name"]: continue   # a copy with no job of its own closes only with its source
        if sha != src and k not in ("review", "resolver") and not name.endswith("-train") and any(_git(repo, "merge-base", "--is-ancestor", x, sha) is not None for x in (src, closed)): continue   # follow-up work on top of it
        if lp.landed_proof(repo, name, main, status_file=history.status_file(root))[0]: continue   # its own landing records it
        if not history.validate_why(f"superseded-by:{job}", repo)[0]: continue
        if k == "review" and lp.unlanded_review_fix(repo, name, main):
            _review_report(root, name, sha)
        history.append_dropped(root, [name], f"superseded-by:{job}", successor=job)
        dropped.add(name)
        _move(root, repo, {"repo": repo, "name": name, "sha": sha, "how": f"superseded-by:{job}", "landing": "", "job": other, "trained": False, "keep": keep})
        out.append(name)
    return out


def _stale(root, repo, item):
    """Why a planned item may no longer move, read fresh ('' when it may): a new job can claim a branch at any time."""
    with _fresh():
        name = item["name"]
        if _live_rev(repo, "refs/heads/" + name) != item["sha"]: return "ref-moved"
        full, short, fam = _branch_keys(name)
        if {full, short, fam} & named(root): return "named-by-brief"
        if name in train_open(root) and not item.get("copy"): return "train-open"
        if not item.get("copy") and not item["trained"] and not name.endswith("-train") and item["job"] and not _status_maps(root)[0].get(item["job"]): return "not-final"
    return ""


def _refs(repo, commands):
    done = landing_state.run_git(repo, "update-ref", "--stdin", input=commands, timeout=60)
    return done is not None and done.returncode == 0


def _finish_repo_of(root, task, name):
    """The repo checkout holding this branch: the job's own repo first, then the configured ones."""
    cwd = task.get("cwd") or ""
    cands = []
    try:
        top = landing_state.git_text(cwd, "rev-parse", "--show-toplevel") if os.path.isdir(str(cwd)) else ""
        if top: cands.append(top)
    except Exception as exc: logging.getLogger(__name__).debug("archive repo top failed: %s", type(exc).__name__)
    cands += [r for r in conf(root)[0] if r not in cands]
    for repo in cands:
        if lp._rev(repo, "refs/heads/" + name) or lp._rev(repo, (lp.ARCHIVE_REF + name)): return repo
    return cands[0] if cands else ""


def finish_branches(root, task):
    """Job-finish: record one state for every branch this job created, reusing plan/_record and proof code.
    landed goes to the landed ledger after proof with its ARCHIVE.tsv row; archived-with-reason gets its ARCHIVE.tsv row,
    the one ledger; open-with-owner is the task row. Never raises, so a finish is never slowed or broken by state recording."""
    try:
        root = pathlib.Path(root)
        branches, job = set(), str(task.get("id") or "")
        tree = task.get("tree") or ()
        if len(tree) > 2 and tree[2]: branches.add(str(tree[2]))
        o = task.get("opts") or {}
        if o.get("branch"): branches.add(str(o["branch"]))
        for b in (task.get("box_refs") or []):
            if b:
                n = str(b).split("@", 1)[0].split(" (", 1)[0].strip()
                if n: branches.add(n)
        if not branches and job and job != "-" and task.get("cwd"):
            branches.add("lane/" + job + "-swarm")
        if not branches: return
        status, dropped = history.status_file(root), _dropped_map(root)
        for name in sorted(branches):
            try: _finish_one(root, task, name, job, status, dropped)
            except Exception as exc:
                logging.getLogger(__name__).warning("branch state job=%s branch=%s failed: %s", job, name, type(exc).__name__)
    except Exception as exc:
        logging.getLogger(__name__).warning("branch state job=%s failed: %s", task.get("id"), type(exc).__name__)


def _open_owner(root, name, job):
    """open with an owner: the task row that owns this branch stays open with owner and branch set (the one task store, no second ledger)."""
    telemetry.finish_open_owner(root, name, job)


def _finish_one(root, task, name, job, status, dropped):
    repo = _finish_repo_of(root, task, name)
    if not repo: return
    main = rebase.default_branch(repo)
    if not main: return
    key, ledger = lp.repo_key(repo), lp.ledger(root)
    head = lp._rev(repo, "refs/heads/" + name)
    arch = lp.lane_ref(repo, name)
    arch = "" if arch and arch.startswith("refs/heads/") else arch
    if head:
        tip = head
        ok, how = lp.landed_proof(repo, name, main, status_file=status)
        if ok:
            commit = lp.landing(root, repo, name, tip, main)[0] or tip
            lp.landed_add(root, name, repo, main, tip=tip, status_file=status)
            if not any(r[1:4] == [key, name, tip] for r in ledger):
                _record(root, {"repo": repo, "name": name, "sha": tip, "how": how or "landed",
                               "landing": commit, "job": job or "-", "trained": False, "keep": ()}, ref="refs/heads/" + name)
        else:
            keys = (name, job) if job else (name,)
            hit = next((k for k in keys if k in dropped), None)
            if hit is not None:
                reason = dropped[hit] or "dropped"
                if not any(r[1:4] == [key, name, tip] for r in ledger):
                    _record(root, {"repo": repo, "name": name, "sha": tip, "how": reason,
                                   "landing": "", "job": job or "-", "trained": False, "keep": ()}, ref="refs/heads/" + name)
            else:
                _open_owner(root, name, job)
        return
    if arch:
        ash = lp._rev(repo, arch)
        ok, how = lp.landed_proof(repo, name, main, status_file=status)
        commit = lp.landing(root, repo, name, ash, main)[0] if ok else ""
        keys = (name, job) if job else (name,)
        hit = next((k for k in keys if k in dropped), None)
        reason = dropped[hit] if hit is not None else ""
        if hit is None and not any(r[2] == name and str(r[5] or "").strip() for r in ledger):
            msg = ""
            try:
                lines = (_git(repo, "reflog", "show", arch) or "").splitlines()
                for line in reversed(lines):
                    if ": archive: " in line:
                        msg = line.split(": archive: ", 1)[1].strip(); break
            except Exception as exc: logging.getLogger(__name__).debug("archive reflog read failed: %s", type(exc).__name__)
            reason = msg or "archived"
        if not any(r[1:4] == [key, name, ash] for r in ledger):
            _record(root, {"repo": repo, "name": name, "sha": ash, "how": reason or "archived",
                           "landing": commit or "", "job": job or "-", "trained": False, "keep": ()}, ref=arch)


def _archive_task(root, item):
    try:
        task_id = item.get("job") or item.get("name") or ""
        why = item.get("reason") or item.get("how") or "archived"
        if task_id and why:
            task_store.archive_task(pathlib.Path(root) / ("telemetry" + ".db"), task_id, why=why)
    except Exception as exc: logging.getLogger(__name__).debug("archive task failed: %s", type(exc).__name__)


def _move(root, repo, item):
    """Archive one branch; '' when moved, else why it stays. A rerun finishes a crashed one."""
    name, sha = item["name"], item["sha"]
    if why := _stale(root, repo, item): return why
    _record(root, item, "refs/heads/" + name)
    mark_siblings(root, item)
    if name in checked_out(repo): _TIDY_REAP(repo, [name], root=root); _APPLY_GIT.clear()
    if why := _stale(root, repo, item): return why
    if name in checked_out(repo): return "checked-out"
    ref, have = _target(repo, item)
    train = None
    if name.endswith("-train"):   # a train run may be using it; held for the one transaction, so a landing tick is not skipped
        train = landing_state.try_lock(root / ".train.lock")
        if not train: return "train-running"
    try: done = landing_state.archive_branch(repo, name, reason=item["how"], archive_ref=ref, expected_sha=sha, expected_archive_sha=have)
    finally:
        if train: train.close()
    if not done: return "ref-moved"
    _APPLY_GIT.clear()   # the move rewrote refs; the worktree listing must be read live before the check below
    if name in checked_out(repo):   # a worktree added since that listing now points at nothing: put the head back
        _refs(repo, f"create refs/heads/{name} {sha}\n" + ("" if have else f"delete {ref} {sha}\n"))
        return "checked-out"
    if (view := _APPLY_VIEW.get()) is not None and view.repo == str(repo): view.moved(name, ref)
    _record_ref(root, item, ref)
    _archive_task(root, item)
    return ""


def apply(root, repo, items):
    """Per branch: re-check, record, mark siblings, drop a clean idle worktree, then move the ref in one transaction."""
    root, moved, skips = pathlib.Path(root), [], collections.Counter()
    view = _ApplyView(repo)
    token = _APPLY_VIEW.set(view)
    try:
        for item in items:
            why = _move(root, repo, item)
            if why: skips[why] += 1
            else: moved.append(item["name"])
    finally:
        _APPLY_VIEW.reset(token)
        view.close()
    _apply_memo_begin()
    return moved, skips


def _linked(repo):
    a = _git(repo, "rev-parse", "--path-format=absolute", "--git-dir")
    return a is None or a != _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")


def sweep(root=ROOT, dry=False, trains=True, R=None, only=None):
    """One archive pass: STATUS, live state and saved verdicts are read once for every repo it plans."""
    with _pass(): return _sweep(root, dry, trains, R, only)


def _sweep(root=ROOT, dry=False, trains=True, R=None, only=None):
    """{"items": planned within the cap, "moved", "deferred", "skips"}. dry writes nothing."""
    root = pathlib.Path(root)
    repos, cap, keep = conf(root, R)
    res = {"items": [], "moved": [], "deferred": [], "skips": collections.Counter(), "review_code": []}
    lock = None
    train_busy = False
    try:
        if not dry:
            lock = landing_state.try_lock(root / ".archive.lock")
            if not lock: res["skips"]["sweep-running"] += 1; return res
            if trains:
                tf = landing_state.try_lock(root / ".train.lock")
                if tf is not None: tf.close()
                else: trains = False; train_busy = True   # a running train would skip every -train move below; do not spend the cap on them
        lists, stayed = {}, collections.Counter()
        for repo in repos:
            if _git(repo, "rev-parse", "--git-dir") is None: continue
            if not dry and _linked(repo):   # a linked worktree shares its main checkout's refs: never move those from here
                res["skips"]["linked-worktree-repo"] += 1; continue
            items, skips = plan(root, repo, trains, keep, only, lists)
            res["skips"] += skips
            res["review_code"] = lists.get("review_code", res["review_code"])
            if train_busy:
                kept = [i for i in items if not i["name"].endswith("-train")]
                res["skips"]["train-running"] += len(items) - len(kept)
                items = kept
            if not dry:
                room = max(cap - len(res["items"]), 0)
                items, late = items[:room], items[room:]
                res["deferred"] += [i["name"] for i in late]
            res["items"] += items
            if not dry and items:
                from swarm.core.config import GIT_CACHE, _PASS_GIT_TTL as ttl_cv
                tok = ttl_cv.set(0.0)   # move-time checks read live state, never the pass cache
                _APPLY_STABLE.clear()
                _apply_memo_wrap()
                try:
                    moved, skips = apply(root, repo, items)
                finally:
                    _apply_memo_unwrap()
                    ttl_cv.reset(tok)
                    GIT_CACHE.clear()   # the moves above rewrote refs this cache still answers for
                res["moved"] += moved; res["skips"] += skips; stayed += skips
        if not dry and (res["moved"] or res["deferred"] or stayed or res["review_code"]):
            with open(root / "ARCHIVE.log", "a") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())} {line(res)}"
                        + (f"; stayed: {', '.join(f'{k} {v}' for k, v in stayed.items())}" if stayed else "")
                        + (f"; deferred: {' '.join(res['deferred'])}" if res["deferred"] else "")
                        + (f"; review-code: {', '.join(res['review_code'])}" if res["review_code"] else "") + "\n")
    finally:
        if lock: lock.close()
    return res


def line(res):
    return f"archived {len(res['moved'])} lane branches, deferred {len(res['deferred'])} over the cap"


_read_cache = landing_state.read_cache


def hook(root, trains=True, R=None, only=None):
    """For the landing paths: never raises, so archiving can neither fail nor undo a landing. '' when nothing moved.
    The train passes only what it just merged: a full plan takes seconds and it holds the train lock; tidy does the rest."""
    try:
        with _read_cache():
            res = sweep(root, trains=trains, R=R, only=only)
        return line(res) if res["moved"] or res["deferred"] else ""
    except Exception as e:
        try:
            with open(pathlib.Path(root) / "ARCHIVE.log", "a") as f: f.write(f"{time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())} failed: {e!r}\n")
        except OSError: pass
        return f"archive failed: {e!r}"


def kind(name):
    n = str(name).removeprefix("refs/heads/").removeprefix("lane/")
    if n.endswith("-train"): return "landing"
    n = n[:-len("-swarm")] if n.endswith("-swarm") else n
    if n.startswith(("rv-", "rvb-", "hamster-rv", "ulrv")) or re.match(r"^rv\d+-", n): return "review"
    if n.startswith(("rb-", "rbb-", "rb4-", "res-", "resb-")): return "resolver"
    return "landing" if n.startswith(("land-", "prep-land", "train-", "merged-")) else "build"

def backlog(root=ROOT, now=None, R=None):
    """{"unmerged", "oldest_days", "superseded", "by_repo", "by_kind"} over the archive repos' lane heads (archived ones are not heads); None without one."""
    root, now = pathlib.Path(root), time.time() if now is None else now
    dropped = {c[0] for c in landing_state.tsv_rows(root / "dropped.tsv") if len(c) > 1 and c[1].startswith(("superseded-by:", "carried-by:"))}
    dm = _dropped_map(root)
    ages, superseded, seen = [], 0, False
    by_repo, by_kind = collections.Counter(), collections.Counter()
    for repo in conf(root, R)[0]:
        main = rebase.default_branch(repo) if _git(repo, "rev-parse", "--git-dir") is not None else ""
        if not main: continue
        seen = True; rname = os.path.basename(repo.rstrip("/")) or repo; by_repo[rname] += 0   # zero is the baseline for a later rise
        main = lp._rev(repo, main) or main   # a commit, so the thousands of landing() calls below need no git call each
        for l in (_git(repo, "for-each-ref", f"--no-merged={main}", "--format=%(refname:short) %(objectname) %(committerdate:unix)", "refs/heads/lane/") or "").splitlines():
            name, sha, ts = l.split(" ")
            if lp.landing(root, repo, name, sha, main)[0]: continue   # landed rebased, waiting for the sweep
            if name in dropped: superseded += 1
            else: ages.append(now - int(ts)); by_repo[rname] += 1; by_kind[kind(name)] += 1
        key = lp.repo_key(repo); why = {r[2] for r in lp.ledger(root) if r[1] == key and r[5].strip()}
        best = {}
        for l in (_git(repo, "for-each-ref", f"--no-merged={main}", "--format=%(refname) %(objectname) %(committerdate:unix)", "refs/archive/lane/") or "").splitlines():
            p = l.split(" ")
            if len(p) != 3: continue
            ref, sha, ts = p; name = lp.lane_name(ref)
            old = best.get(name)
            if old is None or int(ts) > int(old[2]): best[name] = (ref, sha, ts)
        for name, (ref, sha, ts) in best.items():
            if name in why: continue   # archived with a recorded reason
            if name in dm: continue                                             # or a dropped.tsv row, even with an empty reason
            if lp.landing(root, repo, name, sha, main)[0]: continue
            ages.append(now - int(ts)); by_repo[rname] += 1; by_kind[kind(name)] += 1
    return None if not seen else {"unmerged": len(ages), "oldest_days": round(max(ages, default=0) / 86400, 1), "superseded": superseded, "by_repo": dict(by_repo), "by_kind": dict(by_kind)}

def _backlog_history(root):
    hist = collections.defaultdict(dict)
    for c in landing_state.tsv_rows(pathlib.Path(root) / "BACKLOG_DAILY.tsv"):
        if len(c) == 3:
            try: hist[c[0]][c[1]] = int(c[2])
            except ValueError: pass
    return hist

def backlog_daily(root=ROOT, now=None, R=None, write=True, counts=None):
    root, now = pathlib.Path(root), time.time() if now is None else now
    now = now.timestamp() if hasattr(now, "timestamp") else now
    if counts is None:
        b = backlog(root, now=now, R=R)
        if not b: return {}
        counts = b["by_repo"]
    day = time.strftime("%Y-%m-%d", time.gmtime(now)); hist = _backlog_history(root)
    if write:
        hist[day] = dict(counts)
        tmp = root / f".BACKLOG_DAILY.tsv.{os.getpid()}.tmp"
        tmp.write_text("".join(f"{d}\t{r}\t{n}\n" for d in sorted(hist)[-30:] for r, n in sorted(hist[d].items()))); os.replace(tmp, root / "BACKLOG_DAILY.tsv")
    prev, out = max((d for d in hist if d < day), default=None), {}
    for repo, n in counts.items():
        y = hist.get(prev, {}).get(repo) if prev else None
        out[repo] = {"today": n, "yesterday": y, "change": None if y is None else n - y}
    return out


def backlog_rises(daily):
    return sorted(((r, x["today"], x["yesterday"], x["change"]) for r, x in daily.items() if x["change"] is not None and x["change"] > 0), key=lambda t: -t[3])

# ---- landed ledger audit (swarm landed-verify): check each row against git proof, requeue the false ones ----
PLACES = ("queue", "taken", "done", "queue-parked", "queue-merged", "queue-rejected")


def base_id(tid):
    return CHAIN.sub("", tid)


def tid_of_branch(branch):
    b = branch.removeprefix("refs/heads/")
    return rebase.tid(b) if b.startswith("lane/") and b.endswith("-swarm") else ""


_git_rc = lambda repo, *a: landing_state.git_output(repo, *a, timeout=30, errors="replace")


def branch_exists(repo, branch):
    return bool(lp.lane_ref(repo, branch)) or _git_rc(repo, "rev-parse", "--verify", "-q", branch + "^{commit}")[0] == 0


def brief_records(root):
    root, out = pathlib.Path(root), {}
    for place in PLACES:
        d = root / place
        for p in (sorted(d.glob("*.md")) if d.is_dir() else []):
            try: text, mt = p.read_text(errors="replace"), p.stat().st_mtime
            except OSError: continue
            out[p.stem] = {"id": p.stem, "place": place, "text": text, "mtime": mt, "cwd": brief.parse_headers(text)[0].get("cwd", "")}
    return out


def configured_repos(root):
    """Existing repo checkouts from routing plus every cwd named by a brief, most specific first."""
    out = []
    def add(p, ws=""):
        if not isinstance(p, str) or not p.strip(): return
        p = os.path.expanduser(p.strip())
        if not os.path.isabs(p) and ws: p = os.path.join(ws, p)
        p = os.path.realpath(p)
        if os.path.isdir(p) and p not in out: out.append(p)
    try: r = config.load()
    except Exception: r = {}
    repos = r.get("repos") if isinstance(r, dict) else {}
    ws = os.path.expanduser(str(repos.get("workspace", "") or "")) if isinstance(repos, dict) else ""
    if isinstance(repos, dict):
        for key, vals in repos.items():
            if key in ("workspace", "shared_dirs"): continue
            for x in ([vals] if isinstance(vals, str) else vals if isinstance(vals, (list, tuple)) else []): add(x, ws)
    landing = r.get("landing") if isinstance(r, dict) else {}
    if isinstance(landing, dict):
        for x in [*(landing.get("auto") or []), *(landing.get("pr_only") or [])]: add(x, ws)
    for rec in brief_records(root).values(): add(rec.get("cwd", ""), ws)
    return out


def lane_ref_index(repos):
    """branch -> {repo: (full ref, tip)}, one git listing per repo instead of one ref lookup per landed row."""
    out, read = {}, {}
    for repo in repos:
        if (key := lp.repo_key(repo)) not in read: read[key] = lp.lane_tips(repo)   # heads, then archived lanes
        for branch, at in read[key].items(): out.setdefault(branch, {})[repo] = at
    return out


def repo_for_branch(branch, tid, records, repos, index=None):
    """The repo checkout containing this branch ref, preferring the brief's own cwd."""
    cands = []
    if (rec := records.get(tid)) and rec.get("cwd"):
        p = os.path.realpath(os.path.expanduser(rec["cwd"]))
        if os.path.isdir(p): cands.append(p)
    cands += [r for r in repos if r not in cands]
    if index is not None:
        have = set(index.get(branch, ()))
        return next((r for r in cands if r in have), "")
    return next((r for r in cands if branch_exists(r, branch)), "")


def active_lineage(root, tid):
    b = base_id(tid)
    return next((i for i, _, _ in rebase.live_briefs(root) if base_id(i) == b), "")


def lineage_source(records, tid):
    b = base_id(tid)
    recs = [r for r in records.values() if base_id(r["id"]) == b]
    if not recs: return None
    order = {"done": 0, "queue-merged": 1, "queue-parked": 2, "taken": 3, "queue": 4, "queue-rejected": 5}
    return sorted(recs, key=lambda r: (order.get(r["place"], 9), -r["mtime"]))[0]


def lineage_id_exists(root, tid):
    return any((pathlib.Path(root) / d / f"{tid}.md").exists() for d in PLACES)


def next_requeue_id(root, tid):
    for suffix in ["-cont", "-retry", "-rq", *(f"-rq{n}" for n in range(2, 20))]:
        if not lineage_id_exists(root, fit_id("", tid, suffix)): return fit_id("", tid, suffix)
    return fit_id("", tid, "-cont-" + time.strftime("%H%M%S", time.gmtime()))


def requeue_brief(root, entry, records):
    """Queue one continuation with a lineage note; return (state, id)."""
    tid = entry["tid"]
    if active := active_lineage(root, tid): return "active", active
    rec = lineage_source(records, tid)
    if rec is None: return "no-brief", ""
    newid = next_requeue_id(root, tid)
    note = (f"\n\nLineage note: requeued by `swarm landed-verify` because {entry['branch']} was falsely marked landed "
            f"({entry['category']}: {entry['how']}). Continue the original work; do not trust the old landed-ledger row.\n")
    q = pathlib.Path(root) / "queue"; q.mkdir(exist_ok=True)
    tmp = q / f".{newid}.tmp"; tmp.write_text(_derived.mark_derived(root, newid, rec["text"].rstrip() + note, _ROUTING_LOAD())); os.replace(tmp, q / f"{newid}.md")
    return "requeued", newid


def reset_telemetry(root, tids, db):
    """Delete only the lands rows these false landed-ledger rows disprove (same branch; a legacy row by lineage), clear their jobs.landed and reopen disproved landed tasks."""
    db = pathlib.Path(db)
    if not db.exists() or not tids: return 0
    try:
        con = task_store.connect(db, timeout=30, isolation_level="")
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name='lands'").fetchone(): return 0
            n = 0
            for t in set(tids):
                rows = con.execute("SELECT brief_id, job_row_id FROM lands WHERE branch=? OR (branch IS NULL AND (brief_id=? OR job_row_id IN (SELECT id FROM jobs WHERE job=?)))", (f"lane/{t}-swarm", t, t)).fetchall()
                for brief, row in rows:
                    con.execute("DELETE FROM lands WHERE brief_id=?", (brief,))
                    n += con.execute("UPDATE jobs SET landed=0 WHERE id=? AND landed<>0", (row,)).rowcount
            if con.execute("SELECT 1 FROM sqlite_master WHERE name='task'").fetchone():
                left = {task_store.canonical(b) for (b,) in con.execute("SELECT brief_id FROM lands").fetchall()}
                reopen = {task_store.canonical(t) for t in tids} - left
                now = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
                con.executemany("UPDATE task SET state='open', step='queued', why='landing disproved', source_sha=NULL, landed_sha=NULL, changed=? WHERE id=? AND (state='landed' OR step='merged')",
                                [(now, t) for t in sorted(reopen)])
            con.commit(); return n
        finally: con.close()
    except sqlite3.Error: return 0


def _surely_missing(root, e, main_cache, main_sha):
    """Only a row whose work is nowhere on main is requeued: 23 Dec, 365 finished briefs would have been queued again for a missing proof."""
    repo, sha = e["repo"], main_sha.get(e["repo"], "")
    if not (repo and sha and e.get("tip")): return False   # main or the tip could not be read: no answer, no action
    raw = landing_state.json_read(pathlib.Path(root) / "train.json", {})
    train = raw.get("branches", {}) if isinstance(raw, dict) else {}
    if (train.get(e["branch"]) or {}).get("state") == "merged": return False
    if e["category"] == "EMPTY": return e["how"] == "empty" and lp._rev(repo, e["tip"]) in lp.first_parents(repo, sha)
    return not lp.same_tree(repo, main_cache[repo], e["tip"])


def scan(root, db, apply=False, repos=None):
    root = pathlib.Path(root); sf = history.status_file(root)
    try: lines = lp.landed_file(root).read_text(errors="replace").splitlines()
    except OSError: lines = []
    records = brief_records(root)
    repos = list(repos or configured_repos(root))
    index = lane_ref_index(repos)
    entries, main_cache, main_sha = [], {}, {}
    def main_of(repo):
        if repo not in main_cache:
            main_cache[repo] = rebase.default_branch(repo)
            main_sha[repo] = lp._rev(repo, main_cache[repo]) if main_cache[repo] else ""
        return main_sha[repo] or main_cache[repo]
    for lineno, line in enumerate(lines, 1):
        token = line.split()[0] if line.split() else ""
        tid = tid_of_branch(token)
        e = {"line": line, "lineno": lineno, "branch": token, "tid": tid, "category": "NO_BRANCH", "how": "no-branch", "repo": ""}
        if token:
            repo = repo_for_branch(token, tid, records, repos, index)
            if repo:
                e["repo"] = repo
                main = main_of(repo)   # one sha for every row: resolved once
                ref, e["tip"] = index[token][repo]   # done_gaps runs later: the ref may be archived by then
                gone = e["gone"] = ref.startswith(lp.ARCHIVE_REF)
                if gone and main_sha[repo]: ok, how = lp.archived_job(repo, token, e["tip"], main, sf)   # no git call for most: thousands of rows
                else: ok, how = lp.landed_proof(repo, token, main, status_file=sf) if main else (False, "no-main")
                e["how"] = how
                e["category"] = "PROVEN" if ok else "ARCHIVED" if gone or how == "archived, not proven" else "NOT_ANCESTOR" if how == "not-ancestor" else "EMPTY"
        entries.append(e)

    facts, gaps, unreadable, common, want = {}, [], 0, {}, []
    shas = lp.status_shas(sf)
    for e in entries:   # done standard: reported only, a gap never changes the category or requeues
        repo, tip = e["repo"], e.get("tip", "")
        if e.get("gone"): tip = shas.get(e["tid"], "") or (tip if e["category"] == "PROVEN" else "")   # one commit for proof and gaps: STATUS's
        if e["category"] == "NO_BRANCH":   # a cleaned-up job has no branch left: its brief names the repo, STATUS the commit
            cwd, tip = records.get(e["tid"], {}).get("cwd", ""), shas.get(e["tid"], "")
            if not (cwd and tip): continue
            if cwd not in common:
                rc, d = _git_rc(os.path.expanduser(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir")
                common[cwd] = "" if rc else d.removesuffix("/.git")
            repo = common[cwd]
        elif e["category"] not in ("PROVEN", "ARCHIVED"): continue
        if repo and tip: want.append((e, repo, tip))
    full = {repo: lp.revs(repo, [t for _, r, t in want if r == repo]) for repo in {r for _, r, _ in want}}
    for e, repo, tip in want:
        if not (tip := full[repo].get(tip)): continue
        if repo not in facts:
            main_of(repo)
            facts[repo] = lp.done_facts(repo, main_cache[repo], root)
        if facts[repo] is None: unreadable += 1; continue
        e["gaps"] = lp.done_gaps(facts[repo], [e["tid"]], tip, branches=[e["branch"]])
        if e["gaps"] == ["merge"] and lp.same_tree(repo, main_cache[repo], tip):   # main holds the content under other commits
            e["gaps"] = lp.done_gaps(facts[repo], [e["tid"]], tip, branches=[e["branch"]], landed=True)
        gaps.append(e["gaps"])
    bad = [e for e in entries if e["category"] in ("EMPTY", "NOT_ANCESTOR")]
    if apply: bad = [e for e in bad if _surely_missing(root, e, main_cache, main_sha)]
    counts = collections.Counter(e["category"] for e in entries)
    result = {"entries": entries, "done": lp.done_line(gaps, unreadable), "counts": counts, "rows": len(entries), "apply": bool(apply),
              "removed": 0, "requeued": 0, "active": 0, "no_brief": 0, "telemetry_reset": 0, "actions": []}
    if not apply: return result

    rejected = []
    for e in bad:
        state, newid = requeue_brief(root, e, records)
        e["action"] = state + (":" + newid if newid else "")
        result[{"requeued": "requeued", "active": "active", "no-brief": "no_brief"}.get(state, "no_brief")] += 1
        result["actions"].append(f"{e['branch']}\t{e['category']}\t{e['action']}")
        rejected.append(f"{e['branch']}\t{e['category']}\t{e['how']}\t{e['line']}")
    if rejected:
        with open(root / "landed.rejected.tsv", "a") as f: f.write("\n".join(rejected) + "\n")
    bad_branches = {e["branch"] for e in bad if e["branch"]}
    with lp.landed_lock(root):
        ledger = lp.landed_file(root)
        try: current = ledger.read_text(errors="replace").splitlines()
        except OSError: current = []
        keep = [line for line in current if not (line.split() and line.split()[0] in bad_branches)]
        tmp = ledger.with_name("." + ledger.name + ".tmp")
        tmp.write_text("".join(line + "\n" for line in keep)); os.replace(tmp, ledger)
        result["removed"] = len(current) - len(keep)
    result["telemetry_reset"] = reset_telemetry(root, [e["tid"] for e in bad if e["tid"]], db)
    return result


def render(result):
    c, mode = result["counts"], "apply" if result.get("apply") else "dry"
    head = (f"landed-verify {mode}: rows={result['rows']} proven={c.get('PROVEN', 0)} empty={c.get('EMPTY', 0)} "
            f"not_ancestor={c.get('NOT_ANCESTOR', 0)} no_branch={c.get('NO_BRANCH', 0)}" + (f" archived_unproven={c['ARCHIVED']}" if c.get("ARCHIVED") else ""))
    if result.get("apply"):
        head += (f" removed={result['removed']} requeued={result.get('requeued', 0)} active={result.get('active', 0)} "
                 f"no_brief={result.get('no_brief', 0)} telemetry_reset={result['telemetry_reset']}")
    lines = [head, "landed rows: " + result["done"]]
    for e in result["entries"]:
        if e["category"] != "PROVEN":
            lines.append(f"{e['category']}\t{e['branch']}\t{e['how']}" + (" unchanged" if e["category"] in ("NO_BRANCH", "ARCHIVED") else "") + (f" action={e['action']}" if e.get("action") else ""))
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Dry run: what the sweep would archive, and why the rest stays. Writes nothing.")
    ap.add_argument("--root", default=str(ROOT))
    a = ap.parse_args(argv)
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    res = sweep(a.root, dry=True)
    for i in res["items"]:
        print(i["name"], i["sha"], i["how"], sep="\t")
    for entry in res["review_code"]:
        print(f"review-code\t{entry}")
    print(f"would archive {len(res['items'])} (cap {conf(a.root)[1]} per sweep); skipped {sum(res['skips'].values())}")
    for why, n in res["skips"].most_common():
        print(f"skip\t{why}\t{n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
