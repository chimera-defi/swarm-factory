"""Move eligible open lane/*-swarm branches onto the current default-branch tip before reviews and landing.
Only branches listed in LAND_READY.tsv or carrying a live brief (a queued or taken brief for the same branch family) are
restacked. A clean rebase moves the branch (old tip kept at refs/swarm-rebased/<id>); a conflict leaves the
branch untouched and is only counted: the merge train owns every conflict resolver. Known conflicting
(branch sha, main sha) pairs are cached in rebase.json and skipped until either side moves; a live resolver
brief for the branch is folded instead of spawning another one.
A resolver's lane/<tid>-rs tip (or an existing rb-/res- resolver branch) is adopted, old tip kept.
Never touches main, a dirty worktree, or a branch with a running job (taken/<id>.md)."""
import os, pathlib, re, tempfile, time
from swarm.core import config
from swarm.core.config import _origin_default, default_branch
from swarm.core.landing import proof, state as landing_state
from swarm.core.paths import CHAIN, ROOT, id_name, review_stem_matches

OPEN = re.compile(r"^lane/(?!rv-|rv2-|rb-|rbb-|res-|resb-|req-|train-|land-).+-swarm$")


def _g(d, *a, timeout=600):
    return landing_state.run_rc(d, *a, timeout=timeout, config=("user.name=swarm-rebase", "user.email=swarm@localhost"))


def git(d, *a):
    return landing_state.git_str(d, *a, timeout=600, config=("user.name=swarm-rebase", "user.email=swarm@localhost"))


def _ref_value(repo, ref):
    rc, out = _g(repo, "rev-parse", "--verify", "-q", ref)
    return out if rc == 0 and out else None


def _restore_ref(repo, ref, prev):
    if prev:
        _g(repo, "update-ref", ref, prev)
    else:
        _g(repo, "update-ref", "-d", ref)




def fetch_default(repo, timeout=120):
    """Fetch origin's default branch (quiet, short timeout): offline the cached ref still serves. Returns the origin default ref, else ""."""
    ref = _origin_default(repo)
    if ref:
        _g(repo, "fetch", "-q", "origin", ref.split("/", 1)[1], timeout=timeout)
    return ref


def tid(branch):
    return branch.removeprefix("lane/").removesuffix("-swarm")


def family(branch):
    return CHAIN.sub("", tid(branch))


def _brief_base(stem):
    return CHAIN.sub("", stem)


def _brief_for_branch(stem, text, branch, t, fam):
    if re.search(rf"(?<![\w./-]){re.escape(branch)}(?![\w./-])", text): return True
    norm = landing_state.norm_tid
    ct, cf = norm(t), norm(fam)
    base = _brief_base(stem)
    if base in (t, fam) or norm(base) in (ct, cf): return True
    if base.startswith(("rv-", "rv2-")) and norm(_brief_base(re.sub(r"^rv2?-", "", base))) in (ct, cf): return True
    if any(review_stem_matches(stem, x, p) for x in dict.fromkeys((t, fam)) if x for p in ("rv-", "rv2-")): return True
    if stem.startswith(("rbb-", "rb-", "res-", "resb-", "req-")):
        rest = re.sub(r"(-r?\d+)$", "", _brief_base(re.sub(r"^(?:rbb|rb|resb|res|req)-", "", stem)))
        rfam = CHAIN.sub("", rest)
        cr, crf = norm(rest), norm(rfam)
        if {cr, crf} & {ct, cf} or cr.endswith(("-" + ct, "-" + cf)) or crf.endswith(("-" + ct, "-" + cf)): return True
    return False


def live_briefs(root, branch=None, kinds=None):
    """Queued/taken briefs for a branch family: [(id, text, place)]."""
    root, out, t, fam = pathlib.Path(root), [], (tid(branch) if branch else ""), (family(branch) if branch else "")
    for d in ("queue", "taken"):
        dd = root / d
        if not dd.is_dir(): continue
        for p in sorted(dd.glob("*.md")):
            if kinds and not p.stem.startswith(tuple(kinds)): continue
            try: text = p.read_text(errors="replace")
            except OSError: continue
            if branch is None or _brief_for_branch(p.stem, text, branch, t, fam): out.append((p.stem, text, d))
    return out


def conflict_live_briefs(root, branch):
    """Live rb-/rbb-/res-/resb- conflict briefs covering this branch family."""
    return live_briefs(root, branch, kinds=("rb-", "rbb-", "res-", "resb-"))


def running(root, branch, rv=True, own=None):
    """True while a build, review or resolver job owns this branch (its brief sits in taken/ until the job ends).
    own: a job id to leave out, the one asking."""
    t, fam, taken = tid(branch), family(branch), pathlib.Path(root) / "taken"
    if not taken.is_dir(): return False
    for f in taken.glob("*.md"):
        if f.stem == own or (not rv and f.stem.startswith("rv")): continue
        if _brief_for_branch(f.stem, "", branch, t, fam): return True   # its id names this branch or family (incl. rv2-/rb-/res-)
        try: head = re.match(r"(?:[a-z_]+:.*\n)*", f.read_text(errors="replace"))[0]   # header lines only, not the brief's prose
        except OSError: continue
        if f"branch: {branch}" in head.splitlines(): return True
    return False


def worktree_of(repo, branch):
    """(path, dirty) of the worktree that has branch checked out, or (None, False) when the branch is gone.
    A worktree stopped mid-rebase still holds its branch and counts as dirty."""
    cur = None
    for line in (git(repo, "worktree", "list", "--porcelain") or "").splitlines():
        if line.startswith("worktree "): cur = line[9:]
        elif line.startswith("branch ") and cur and line[7:] == "refs/heads/" + branch:
            p = pathlib.Path(cur)
            if not p.is_dir(): return None, False   # prunable/removed worktree: treat the branch as gone
            rc, out = _g(p, "status", "--porcelain")
            return str(p), (rc != 0 or bool(out))
        elif line == "detached" and cur:
            d = git(cur, "rev-parse", "--absolute-git-dir")
            for f in ("rebase-merge/head-name", "rebase-apply/head-name") if d else ():
                try: held = (pathlib.Path(d) / f).read_text().strip()
                except OSError: continue
                if held == "refs/heads/" + branch: return cur, True
    return None, False


def _move(repo, branch, new, old):
    """Point branch at new, unless it left old meanwhile or a worktree holds it (update-ref alone would not mind either)."""
    return worktree_of(repo, branch)[0] is None and _g(repo, "update-ref", f"refs/heads/{branch}", new, old)[0] == 0


def rebase_branch(repo, branch, main, root=ROOT, dry=False):
    """('clean'|'noop'|'conflict'|'dirty'|'skip', old_sha). In a clean worktree rebase in place; otherwise in a throwaway worktree."""
    old = git(repo, "rev-parse", branch)
    if git(repo, "rev-list", "--count", f"{branch}..{main}") in ("", "0"): return "noop", old
    if dry: return "clean", old
    wt, dirty = worktree_of(repo, branch)
    if wt and dirty: return "dirty", old
    if not old: return "skip", ""
    if git(repo, "rev-list", "--merges", "-n1", f"{main}..{branch}"):
        return "skip", old   # a rebase drops merge commits with the conflict resolutions in them: the train merges main in instead
    ref = f"refs/swarm-rebased/{tid(branch)}"
    prev = _ref_value(repo, ref)
    tmp = None
    try:
        if not wt:
            tmp = tempfile.mkdtemp(prefix="swarm-rebase-")
            pathlib.Path(tmp).rmdir()
            _g(repo, "worktree", "prune")
            rc, _ = _g(repo, "worktree", "add", "-q", "--detach", tmp, branch)
            if rc:
                return "skip", old
            wt = tmp
        d = pathlib.Path(git(wt, "rev-parse", "--git-dir") or ".git")
        gd = d if d.is_absolute() else pathlib.Path(wt) / d
        gone = lambda: (gd / "rebase-merge").exists() or (gd / "rebase-apply").exists()
        def unwind(force=False):
            _g(wt, "rebase", "--abort")
            if gone():
                _g(wt, "rebase", "--quit")
                if force: _g(wt, "checkout", "-q", "--force", branch)
        if gone(): unwind()
        if not tmp:   # an in-place rebase moves the branch itself: keep the old tip before it starts
            rc, _ = _g(repo, "update-ref", ref, old)
            if rc:
                return "skip", old
        rc, _ = _g(wt, "rebase", main)
        if rc:
            unwind(not tmp)
            if not tmp and git(repo, "rev-parse", branch) == old:
                _restore_ref(repo, ref, prev)
            return "conflict", old
        new = git(wt, "rev-parse", "HEAD")
        if not new:
            return "skip", old
        if tmp:
            rc, _ = _g(repo, "update-ref", ref, old)
            if rc:
                return "skip", old
            if not _move(repo, branch, new, old):
                _restore_ref(repo, ref, prev)
                return "skip", old
        return "clean", old
    finally:
        if tmp:
            _g(repo, "worktree", "remove", "--force", tmp)
            _g(repo, "worktree", "prune")


def _until_ts(value):
    """Epoch seconds for a hold's until: a number as-is, an ISO-8601 string (Z allowed), else None (never expires)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None

def _branch_aliases(branch):
    """A branch plus its rv-/rv2- review branch names, in both directions."""
    b = str(branch or "").strip()
    if not b: return set()
    out = {b}
    if b.startswith("lane/"):
        rest = b[len("lane/"):]
        base = next((rest[len(p):] for p in ("rv-", "rv2-") if rest.startswith(p)), None)
        if base is not None:
            out.update({"lane/" + base, *(f"lane/{p}{base}" for p in ("rv-", "rv2-"))})
        else:
            out.update(f"lane/{p}{rest}" for p in ("rv-", "rv2-"))
    return out

def _hold_for(holds, repo, branch):
    """The hold covering this repo and branch: a repo-wide hold wins, else a branch hold for it or its rv branch."""
    rp = os.path.realpath(os.path.expanduser(str(repo)))
    if rp in holds: return holds[rp]
    for b in _branch_aliases(branch):
        if h := holds.get((rp, b)): return h
    return None

def _covers(xs, repo):
    """A routing list entry may be a basename or a path; compare repos by real canonical path."""
    real, base = os.path.realpath(repo), os.path.basename(os.path.realpath(repo))
    return any((s := os.path.expanduser(str(x))) == base or os.path.realpath(s) == real for x in ([xs] if isinstance(xs, (str, os.PathLike)) else xs or []))
def _active_holds(entries, now):
    """The holds that still stand, {realpath: {owner, why, until}} plus {(realpath, branch): {...}} for
    entries naming a branch (that branch and its rv branch only). A structured entry {repo, owner, until, why[, branch]}
    lapses once now > until, so an expired hold never blocks the train; a plain repo name (legacy) is held until cleared."""
    if isinstance(entries, dict):   # a single structured entry, or a legacy {repo: why} mapping
        entries = [entries] if entries and {"repo", "owner", "until", "why"} & set(entries) else [
            {**v, "repo": v.get("repo") or k} if isinstance(v, dict) else {"repo": k, "why": v if isinstance(v, str) else ""}
            for k, v in entries.items()]
    out = {}
    for e in entries or []:
        repo = owner = why = branch = ""
        until = None
        if isinstance(e, dict):
            repo = str(e.get("repo") or "")
            owner = str(e.get("owner") or "operator")
            why = str(e.get("why") or "")
            branch = str(e.get("branch") or "").strip()
            until = _until_ts(e.get("until"))
        elif isinstance(e, str):
            repo = e
        repo = repo.strip()
        if not repo or (until is not None and now > until):
            continue
        val = {"owner": owner or "operator", "why": why.strip() or "held", "until": until}
        if isinstance(e, dict) and e.get("since") not in (None, ""): val["since"] = _until_ts(e.get("since"))
        if not os.path.dirname(repo) and not repo.startswith("~"):
            repo = os.path.join(config.load().get("repos", {}).get("workspace") or "", repo)
        rp = os.path.realpath(os.path.expanduser(repo))
        if branch:
            out[(rp, branch)] = {**val, "branch": branch}
        else:
            out[rp] = val
    return out


def _resolution_branch(repo, branch, main, root, branches):
    """Resolver output for lane/<tid>-swarm: lane/<tid>-rs (new convention), or an existing rb-/res- branch not still running."""
    name = id_name(pathlib.Path(repo).name)
    t = tid(branch); ct = landing_state.norm_tid(t)
    ts = list(dict.fromkeys((t, ct)))
    cands = [f"lane/{t}-rs", f"lane/rb-{name}-{t}-swarm", f"lane/rb-{t}-swarm", f"lane/rb-{name}-{t}-rs", f"lane/res-{t}-swarm"]
    if ct != t:
        cands += [f"lane/{ct}-rs", f"lane/rb-{name}-{ct}-swarm", f"lane/rb-{ct}-swarm", f"lane/rb-{name}-{ct}-rs", f"lane/res-{ct}-swarm"]
    cands += sorted(b for b in branches if re.fullmatch(rf"lane/res-(?:{re.escape(t)}|{re.escape(ct)})-\d+-(swarm|rs)", b))
    found = [c for c in dict.fromkeys(cands) if c != branch and c in branches and not running(root, c)]
    for c in found:
        if c.endswith("-rs"):
            return c
    main_tip = git(repo, "rev-parse", main)
    for c in found:
        if _g(repo, "merge-base", "--is-ancestor", main, c)[0] == 0 and git(repo, "rev-parse", c) != main_tip:
            return c
    return None


def _adopt_resolution(repo, branch, main, root, branches):
    """Move lane/<tid>-swarm to the resolver tip, keeping the old tip in refs/swarm-rebased/<tid>."""
    src = _resolution_branch(repo, branch, main, root, branches)
    old = git(repo, "rev-parse", branch)
    new = git(repo, "rev-parse", src) if src else ""
    if not src or not old or not new or old == new or conflict_live_briefs(root, branch):
        return False
    if new in git(repo, "rev-list", "--first-parent", main).split() and any(l.startswith("+") for l in proof.cherry_lines(repo, main, old)):
        return False   # the resolver left nothing of its own, only a commit main has been at: adopting it would drop the lane's work
    ref = f"refs/swarm-rebased/{tid(branch)}"
    prev = _ref_value(repo, ref)
    rc, _ = _g(repo, "update-ref", ref, old)   # never move without the old tip saved
    if rc:
        return False
    wt, dirty = worktree_of(repo, branch)
    if wt and not dirty: _g(wt, "checkout", "-q", "--detach")
    moved = _move(repo, branch, new, old)
    if not moved:
        if wt and not dirty: _g(wt, "checkout", "-q", branch)
        if git(repo, "rev-parse", branch) == old: _restore_ref(repo, ref, prev)
    return moved


def auto_repos(cfg, root):
    """Repos the train merges into local main itself."""
    full = lambda k, d: {os.path.realpath(os.path.expanduser(str(x))) for x in cfg.get(k, d)}
    return sorted(full("auto", [root]) - full("pr_only", []))


def landing_repos(cfg, root):
    """Every repo the landing duties cover: merged locally (auto) or left for an owner PR (pr_only)."""
    return sorted({os.path.realpath(os.path.expanduser(str(x))) for x in [*(cfg.get("auto") or [str(root)]), *cfg.get("pr_only", [])]})


def _cont_count(name):
    """How many -cont suffixes a brief/branch name already carries."""
    return len(re.findall(r"-cont(?=-|$)", name))


def _unpushed_base(repo, main, branch):
    """A PR-only repo's local default sha when origin lags it and the branch was built on it: rebasing onto the older origin would show already-landed local commits as the job's work."""
    if not main.startswith("origin/"):
        return ""
    name = main.removeprefix("origin/")
    for b in dict.fromkeys((name, "main", "master")):
        sha = git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{b}") if b else ""
        if not sha or sha == git(repo, "rev-parse", main):
            continue
        if _g(repo, "merge-base", "--is-ancestor", main, sha)[0] == 0 and _g(repo, "merge-base", "--is-ancestor", sha, branch)[0] == 0:
            return sha
    return ""


def _landing_cfg():
    """The landing section of the one config file, else {}."""
    try: return config.load().get("landing", {}) or {}
    except (OSError, ValueError, TypeError, KeyError): return {}


def tick(root=None, cfg=None, dry=False):
    """Rebase every open lane/*-swarm branch in landing.auto and pr_only repos that is behind its default branch and whose worktree is clean or gone."""
    root = pathlib.Path(root or ROOT)
    if cfg is None:
        cfg = _landing_cfg()
    state_f = root / "rebase.json"
    st = landing_state.json_read(state_f, {})
    if not isinstance(st, dict):
        st = {}
    cache = st.setdefault("conflicts", {})
    clean, noop, conflicts, dirty, would, cached, folded, held, stranded = [], 0, [], 0, 0, 0, 0, 0, 0
    holds = _active_holds(cfg.get("hold", []), time.time())
    pr_only = {os.path.realpath(os.path.expanduser(str(x))) for x in (cfg.get("pr_only") or [])}
    for repo in landing_repos(cfg, root):
        if not os.path.isdir(repo):
            continue
        is_pr = os.path.realpath(repo) in pr_only
        if is_pr and not dry:
            fetch_default(repo)   # a PR-only repo rebases onto fetched origin/<default>, never local main (which can be ahead)
        main = default_branch(repo, pr_only=is_pr)
        if not main or main == "HEAD":
            continue
        if not dry:
            _g(repo, "worktree", "prune")   # drop registrations whose directory is gone, so a throwaway add is allowed
        base = git(repo, "rev-parse", main)
        all_lane = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/lane/").splitlines()
        refs = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/lane/*-swarm").splitlines()
        ready = landing_state.ready_branches(root, repo)
        for branch in refs:
            if not OPEN.match(branch) or (branch not in ready and not live_briefs(root, branch)) or running(root, branch):
                continue
            if _hold_for(holds, repo, branch):
                held += 1
                continue
            key = f"{repo}\0{branch}"
            branch_sha = git(repo, "rev-parse", branch)
            if is_pr and _unpushed_base(repo, main, branch):
                stranded += 1   # keep the branch on the unpushed local base rather than rewind it onto origin
                continue
            adopted = not dry and _g(repo, "merge-base", "--is-ancestor", branch, main)[0] != 0 \
                and _adopt_resolution(repo, branch, main, root, all_lane)
            if adopted:
                clean.append(branch); cache.pop(key, None); branch_sha = git(repo, "rev-parse", branch)
            if cache.get(key) == [branch_sha, base]:
                if not dry:
                    cached += 1
                    folded += bool(conflict_live_briefs(root, branch))
                continue
            if _g(repo, "merge-base", "--is-ancestor", branch, main)[0] == 0 or int(git(repo, "rev-list", "--count", f"{branch}..{main}") or 0) == 0:
                continue
            if dry:
                wt, is_dirty = worktree_of(repo, branch)
                if wt and is_dirty: dirty += 1
                else: would += 1
                continue
            saved = f"refs/swarm-rebased/{tid(branch)}"
            before = _ref_value(repo, saved) if adopted else None
            status, _ = rebase_branch(repo, branch, main, root)
            if status == "clean":
                if before: _restore_ref(repo, saved, before)   # adopted this tick: the saved tip stays the pre-resolution work, not the resolver's
                if not adopted: clean.append(branch)
                cache.pop(key, None)
            elif status == "noop": noop += 1
            elif status == "dirty": dirty += 1
            elif status == "conflict":
                conflicts.append(branch)   # counted only: the merge train owns every resolver
                cache[key] = [branch_sha, base]
                folded += bool(conflict_live_briefs(root, branch))
                landing_state.json_write(state_f, st)
    if not dry:
        landing_state.json_write(state_f, st)
    if dry:
        return f"rebase dry: {would} would rebase, {held} held, {stranded} kept on an unpushed base"
    return (f"rebase: {len(clean)} rebased, {cached} cached, {len(conflicts)} conflicts, "
            f"{folded} briefs folded, {dirty} dirty, {noop} noop, {held} held, {stranded} kept on an unpushed base")


restack = rebase_branch
