"""Git worktree preparation and branch helpers for the runner; git calls go through the runner hook."""
import hashlib, os, pathlib, re, shutil
from swarm.core import pools
from swarm.core.landing import state as landing_state
_run = None   # the runner module, set by the runner: this module may not import it
_git = lambda *a, **k: _run.git(*a, **k)
def configure(run_module=None):
    global _run
    if run_module is not None: _run = run_module
def _head_branch(path):
    """The checked-out branch name (works on an unborn branch), "HEAD" when detached, else None."""
    b = _git(path, "symbolic-ref", "--short", "-q", "HEAD")
    if b: return b
    return _git(path, "rev-parse", "--abbrev-ref", "HEAD")
def prior_branch(top, tid):
    """The branch a -cont/-retry brief resumes: its nearest predecessor's lane branch that still exists."""
    cands = [f"{o}-cont-cont", f"{o}-cont", f"{o}-retry", f"{o}-rq", o] if tid.endswith("-s1") and (o := tid[:-3]) else []
    while (m := re.search(r"-(cont|retry|rq)$", tid)):
        tid = tid[:m.start()]; cands.append(tid)
    for t in cands:
        if ref := _run.lp.lane_ref(top, f"lane/{t}-swarm"): return ref.removeprefix("refs/heads/")
def default_branch(top, pr_only=False):
    """The repo's default branch's current tip, local when present; a PR-only repo bases on fetched origin's default instead."""
    return _run.rebase.default_branch(top, pr_only=pr_only)
def review_rebase(task, top):
    """Before an rv job starts: rebase the branch it reviews onto the latest default tip, point the brief's diff at that tip, and return the branch to review from."""
    src = task["cwd"]; br = _head_branch(src) or ""
    if not br.startswith("lane/") or br.startswith(("lane/rv-", "lane/train-", "lane/land-")): return None
    repo = _git(src, "rev-parse", "--show-toplevel") or top; pr = pr_only_repo(repo)
    if pr: _run.rebase.fetch_default(repo)
    main = default_branch(repo, pr_only=pr)
    if not main or main == "HEAD" or _run.rebase.running(_run.ROOT, br, rv=False): return None
    if int(_git(repo, "rev-list", "--count", f"{br}..{main}") or "0") > 0:
        if not (lock := landing_state.try_lock(_run.ROOT / ".train.lock")): return None   # a landing pass may be on this branch: review it as it is
        with lock:
            if _run.rebase.rebase_branch(repo, br, main, _run.ROOT)[0] != "clean": return None
    if tip := _git(repo, "rev-parse", main): task["brief"] = re.sub(r"commits \w+\.\.HEAD", f"commits {tip[:10]}..HEAD", task["brief"], count=1)
    return br
def branch_worktree(top, branch):
    """Path of the worktree that already has branch checked out in this repo, else None."""
    want = f"branch refs/heads/{branch}"
    for block in (_git(top, "worktree", "list", "--porcelain") or "").split("\n\n"):
        lines = block.splitlines()
        wt = next((l.removeprefix("worktree ") for l in lines if l.startswith("worktree ")), "")
        if wt and want in lines: return pathlib.Path(wt)
def release_finished_worktree(top, path, branch):
    """Remove a job's worktree after it ends when the tree is clean and its HEAD is on branch; branch and commits stay.
    Returns True when removed; dirty, detached or unbranched work stays on disk."""
    if not path or not branch or not owns_worktree(path): return False
    p = pathlib.Path(path)
    if not p.is_dir() or p.is_symlink(): return False
    status = _git(path, "status", "--porcelain")
    if status is None or status != "": return False
    head = (_git(path, "rev-parse", "HEAD") or "").strip()
    ref = f"refs/heads/{branch}"
    if not head or _git(top, "rev-parse", "--verify", "-q", ref) is None: return False
    if _git(top, "merge-base", "--is-ancestor", head, ref) is None: return False
    if not _only_build_ignored(str(p)): return False
    if _run.git(top, "worktree", "remove", str(p)) is not None: return True
    # the tree is confirmed clean above: --force only clears ignored build dirs (.venv, caches) or submodule dirs
    return _run.git(top, "worktree", "remove", "--force", str(p)) is not None
def _only_build_ignored(path):
    """True when every ignored path in the clean worktree is a regenerable build dir; an ignored result file (reports/*.md) stays."""
    from swarm.core import clean
    st = _git(path, "status", "--porcelain", "--ignored=traditional")
    if st is None: st = _git(path, "status", "--porcelain", "--ignored")
    if st is None: return False
    for line in st.splitlines():
        if not line.startswith("!! "): continue
        e = line[3:].strip().rstrip("/"); parts = e.split("/"); regen = False
        for i, part in enumerate(parts):
            if part not in clean.REGEN: continue
            dp = os.path.join(path, *parts[:i + 1])
            if not os.path.isdir(dp) or os.path.islink(dp) or os.path.realpath(dp) != dp: continue
            need = clean.MARK.get(part, ())
            if not need or any(os.path.isfile(os.path.join(dp, m)) and not os.path.islink(os.path.join(dp, m)) for m in need):
                regen = True; break
        if not regen: return False
    return True
def owns_worktree(path):
    """True when path is a swarm-managed worktree under WORK (not the live checkout or another owner's worktree)."""
    try: rp, rw = pathlib.Path(path).resolve(), _run.WORK.resolve()
    except OSError: return False
    return rp != rw and rp.is_relative_to(rw)
def main_worktree(path):
    """The repo's main worktree (the shared checkout) for a path inside the repo, else None; git lists it first."""
    for line in (_git(path, "worktree", "list", "--porcelain") or "").splitlines():
        if line.startswith("worktree "): return line[len("worktree "):]
def stray_shared_commit(shared, head0, said):
    """(sha, n) when the shared checkout gained commits this job made since head0; the job's own log (said) decides which are its commits."""
    if not shared or not head0 or not said: return None
    rows = (_git(shared, "log", "--first-parent", "--no-merges", "--format=%H%x09%s", f"{head0}..HEAD") or "").splitlines()
    ran = {m[1] for m in re.findall(r"""\bgit\b[^\n]*?\bcommit\b[^\n]*?\s(?:-[a-z]*m|--message)[ =]?(\\?["'])(.+?)(?:\1|\\n|$)""", said, re.M)} if rows else set()
    shas = [s for s, _, subject in (r.partition("\t") for r in rows) if re.search(rf"(?:\[[^\]\n]* |^ok ){s[:7]}", said, re.M) or subject in ran]
    return (shas[0], len(shas)) if shas else None
def stray_marker(task, log):
    """Detail of the "warning shared-checkout-commit" row for a commit this job made in the shared checkout ("" when none): visible, never reset."""
    try: said = _run.CHECK_ANSI.sub("", (_run.OUT / log).read_text(errors="replace"))
    except (OSError, TypeError): return ""
    sc = stray_shared_commit(task.get("shared"), task.get("shared_head"), said)
    return f"at={sc[0][:12]} n={sc[1]}" if sc else ""
def rewrite_brief_paths(brief, shared, wt):
    """Point host paths under a brief's main checkout at the job worktree; paths outside any repo stay unchanged."""
    if not brief or not shared or not wt: return brief
    done, shared, wt = brief, str(shared).rstrip("/"), str(wt).rstrip("/")
    variants = {shared}
    try:
        rel = os.path.relpath(shared, os.path.expanduser("~"))
        if not rel.startswith(".."): variants.add("~/" + rel)
    except ValueError: pass
    for v in sorted(variants, key=len, reverse=True):
        done = re.sub(re.escape(v) + r"(?![A-Za-z0-9_.-])", lambda _m, w=wt: w, done)
    return done
def shared_snapshot(shared):
    """{path: content hash} of the main checkout's dirty tracked and untracked non-ignored files (None when unreadable), to find edits made during a job.
    An untracked file's value starts with "new:" and holds size and mtime, never its contents. A wholly untracked folder is one "dir/" entry:
    listing every file in it took 47 s and the whole interpreter on a checkout with 1.2 million of them, and an untracked change only ever warns."""
    if not shared: return None
    tracked = _git(shared, "diff", "HEAD", "--name-only", "-z")
    untracked = _git(shared, "ls-files", "--others", "--exclude-standard", "--directory", "--no-empty-directory", "-z")
    if tracked is None or untracked is None: return None
    def digest(p, untracked_file=False):
        path = pathlib.Path(shared) / p
        try:
            if untracked_file:
                st = path.stat()
                return f"new:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"
            return hashlib.sha1(path.read_bytes()).hexdigest()
        except OSError: return "new:" if untracked_file else ""
    out = {}
    for p in tracked.split("\0"):
        if p: out[p] = digest(p)
    for p in untracked.split("\0"):
        if p and p not in out: out[p] = digest(p, True)
    return out
WROTE = re.compile(r"(?i)\b(?:edit(?:ed)?|writ(?:e|ing|ten)|wrote|updated?|(?:add|delete) file|patched|sed\s+-\w*i|perl\s+-\w*i|tee|mv|rm|truncate|git\b[^\n]*?\b(?:add|apply|checkout|restore|reset|stash))\b|>\s*[\"']?$")
def wrote_shared(said, shared, path, cwd=None):
    """True when the job's log shows a write to this file of the shared checkout: a write word before the file's shared path on one line.
    A bare file name or the checkout's path is no proof: the job's own worktree has the same names and other sessions edit the checkout."""
    root = str(shared).rstrip("/"); roots = {root, re.sub(r"^" + re.escape(os.path.expanduser("~")) + r"(?=/)", "~", root)}
    if cwd: roots.add(os.path.relpath(root, cwd))
    names = "|".join(re.escape(r) for r in sorted(roots, key=len, reverse=True))
    full = re.compile(rf"(?<![\w./~-])(?:{names})/$"); entered = re.compile(rf"(?:\bcd\s+|\bgit\s+-C\s+)[\"']?(?:{names})[\"']?(?=[\s;&])")
    for m in re.finditer(re.escape(path) + r"(?![\w/-]|\.\w)", said):
        line, after = said[max(said.rfind("\n", 0, m.start()) + 1, m.start() - 400):m.start()], said[m.end():m.end() + 60]
        if at := full.search(line): line = line[:at.start()]
        elif re.search(r"[\w./~-]$", line) or not entered.search(line): continue
        if re.search(r"<\s*[\"']?$", line): continue   # read as input
        if WROTE.search(line) or re.match(r"\\?\"\s*,\s*\\?\"kind\\?\":\s*\\?\"(?:update|add|delete)", after): return True
        if re.search(r"\bcp\b[^\n;&|]*$", line) and re.match(r"[\"']?\s*(?:$|[\n;&|])", after): return True   # only the last name is written
    return False
def stray_shared_change(task, log):
    """Detail of main-checkout changes this job made during its run ("" when none): commits, else dirty tracked files, else new untracked ones."""
    try: said = _run.CHECK_ANSI.sub("", (_run.OUT / log).read_text(errors="replace"))
    except (OSError, TypeError): return ""
    shared = task.get("shared")
    if not shared or task["id"].startswith(("land-", "landhost-")): return ""   # landing jobs merge and update the shared checkout by design
    sc = stray_shared_commit(shared, task.get("shared_head"), said)
    if sc: return f"commits={sc[0][:12]} n={sc[1]}"
    before = task.get("shared_state")
    if before is None: return ""
    after = shared_snapshot(shared)
    if after is None or after == before: return ""
    changed = sorted(p for p in {*before, *after} if before.get(p) != after.get(p))
    hit = [p for p in changed if wrote_shared(said, shared, p, (task.get("tree") or (None, None))[1])]
    def committed_new(p):
        return (not after.get(p) and str(before.get(p) or "").startswith("new:")
                and bool((_git(shared, "ls-files", "-z", "--", p) or "").strip("\0")))
    new = {p for p in hit if all(v is None or v.startswith("new:") for v in (before.get(p), after.get(p))) and not committed_new(p)}
    if tracked := [p for p in hit if p not in new]: return "tracked=" + ",".join(tracked[:8])
    return ("untracked=" + ",".join(hit[:8])) if hit else ""   # the caller warns: a stray new file harms nobody's edits
def pr_only_repo(top):
    """True when this repo is in the routing config landing.pr_only: a new lane branch is cut from fetched origin's default, never local main."""
    try: repos = (pools.R.get("landing") or {}).get("pr_only") or []
    except AttributeError: repos = []
    return any(_run.repo_root(top) == os.path.realpath(os.path.expanduser(str(x))) for x in repos)
def seed_cache(top, path, rel):
    """Link (or copy) a brief's `cache:` folder from the repo into a fresh worktree; refused when it escapes the repo."""
    rel = (rel or "").strip().replace("\\", "/")
    if not rel: return
    top, src = pathlib.Path(top).resolve(), (pathlib.Path(top) / rel).resolve()
    if pathlib.Path(rel).is_absolute() or ".." in rel.split("/") or not src.is_relative_to(top):
        raise RuntimeError(f"cache {rel!r} is outside the repo {top}")
    rel = rel.strip("/")
    dest = pathlib.Path(path) / rel
    if dest.exists() or dest.is_symlink() or not src.is_dir(): return
    dest.parent.mkdir(parents=True, exist_ok=True)
    try: os.symlink(src, dest, target_is_directory=True)
    except OSError: shutil.copytree(src, dest, symlinks=True); return
    if _git(path, "check-ignore", "-q", rel) is None:
        dest.unlink(); shutil.copytree(src, dest, symlinks=True)


def worktree(task):
    """Give a task in a git repo its own worktree and branch (left alone checkout), branching off default for parallel briefs."""
    top = _git(task["cwd"], "rev-parse", "--show-toplevel")
    if not top: return task["cwd"], None
    o = task.get("opts", {}); path = _run.WORK / (o.get("worktree") or task["id"])
    if path.resolve() == _run.WORK.resolve() or not path.resolve().is_relative_to(_run.WORK.resolve()): raise RuntimeError(f"worktree {path} is outside {_run.WORK}")
    branch = o.get("branch") or f"lane/{task['id']}-swarm"; par, pr = _run.parallel_task(task), pr_only_repo(top)
    if pr: _run.rebase.fetch_default(top)
    reviewed = (o.get("at") or review_rebase(task, top)) if task["id"].startswith("rv") else None
    mains = {default_branch(top), default_branch(top, pr_only=pr)}
    linked = par and not owns_worktree(top) and not (_head_branch(top) or "").startswith("held/") and _git(top, "rev-parse", "--absolute-git-dir") != _git(top, "rev-parse", "--path-format=absolute", "--git-common-dir") and all(_git(top, "merge-base", "--is-ancestor", "HEAD", m) is None for m in mains)
    fresh = par and not linked or pr and not par and not task["id"].startswith("rv") and any(_git(top, "merge-base", "--is-ancestor", "HEAD", m) is not None for m in mains)
    with pools.lock:
        base = _git(top, "rev-parse", reviewed) if reviewed else (_git(top, "rev-parse", default_branch(top, pr_only=pr) if fresh else "HEAD") or _git(top, "rev-parse", "HEAD"))
        prior = prior_branch(top, task["id"]); start = prior or reviewed or (base if par or fresh else None)
        if not path.exists():
            existing = branch_worktree(top, branch)
            if existing and existing.exists() and existing.resolve() != pathlib.Path(_run.repo_root(top)).resolve():
                ours = branch.startswith("lane/") or existing.resolve() == pathlib.Path(top).resolve()   # a job branch, or the checkout the brief itself names
                if not owns_worktree(existing) and not (ours and _git(existing, "status", "--porcelain") == ""): raise RuntimeError(f"{branch} is checked out outside {_run.WORK}, in {existing}: a job would commit that checkout's files")
                path = existing
        if path.exists():
            here = _head_branch(path)
            if _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir") != _git(top, "rev-parse", "--path-format=absolute", "--git-common-dir"): raise RuntimeError(f"worktree {path.name} belongs to another repo")
            if here not in (branch, "HEAD", None) and path == _run.WORK / task["id"] and _git(path, "status", "--porcelain") == "" and _git(path, "switch", branch) is not None: here = branch
            if here != branch:
                if path != _run.WORK / task["id"] or _git(path, "status", "--porcelain"):
                    raise RuntimeError(f"worktree {path.name} is on {here or 'no branch'}, not {branch}, and is shared or has uncommitted work")
                head = _git(path, "rev-parse", "HEAD") or ""
                ref_tip = _git(top, "rev-parse", "-q", "--verify", f"refs/heads/{here}") if here not in (None, "", "HEAD") else ""
                if head and (here in (None, "", "HEAD") or not ref_tip or _git(top, "merge-base", "--is-ancestor", head, ref_tip) is None): _git(top, "update-ref", f"refs/swarm-left/{path.name}-{head[:12]}", head)
                if _git(top, "rev-parse", "-q", "--verify", f"refs/heads/{branch}"): _git(path, "checkout", "-q", branch)
                else: _git(path, "checkout", "-q", "-B", branch, *([start or head] if (start or head) else []))
                here = _head_branch(path)
                if here != branch: raise RuntimeError(f"worktree {path.name} is still on {here or 'no branch'}, not {branch}")
        elif _git(top, "worktree", "add", str(path), "-b", branch, *([start] if start else [])) is None and _git(top, "worktree", "add", str(path), branch) is None: raise RuntimeError("git worktree add failed")
        if base: base = _git(path, "merge-base", base, "HEAD") or base
    seed_cache(top, path, o.get("cache"))
    cwd = path / os.path.relpath(task["cwd"], top)
    if isinstance(task, dict) and "untracked0" not in task:
        snap = {}
        for p in (_git(path, "ls-files", "--others", "--exclude-standard", "-z") or "").split("\0"):
            if not p: continue
            try: snap[p] = hashlib.sha1((pathlib.Path(path) / p).read_bytes()).hexdigest()
            except OSError: pass
        task["untracked0"] = snap
    return str(cwd if cwd.is_dir() else path), (top, path, branch, base)
