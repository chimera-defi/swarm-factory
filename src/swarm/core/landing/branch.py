"""The landing pass's view of one repo: git and ledger helpers, holds, the undo list, the merge gates, the train worktree and the status line. merge_train.py injects the names this one may not import."""
import os, pathlib, re, subprocess, time

from swarm.core import history
from swarm.core.landing import proof, ready as _rd, restack, state as landing_state
from swarm.core.landing.resolve import _conflict_hash, _merge_tree, _mergiraf_exe
from swarm.core.landing.testrun import _tested_tids, _tested_verdicts
from swarm.core.paths import ROOT

# Injected by merge_train.py; each default keeps this module importable and testable on its own.
_ROUTING_LOAD = lambda: {}   # routing.load
_HEADER_KEYS = ()            # routing.HEADER_KEYS

# mergiraf v0.20.0 x86_64-unknown-linux-gnu static binary from codeberg releases; only this exact binary runs as a merge driver
MERGIRAF_GLOBS = ("*.java","*.properties","*.kt","*.kts","*.rs","*.go","go.mod","go.sum","go.work.sum","*.ini","*.js","*.jsx","*.mjs","*.cjs","*.json","*.yml","*.yaml","pyproject.toml","*.toml","*.html","*.htm","*.xhtml","*.xml","*.c","*.h","*.cc","*.hh","*.cpp","*.hpp","*.cxx","*.hxx","*.c++","*.h++","*.mpp","*.cppm","*.ixx","*.tcc","*.cs","*.dart","*.dts","*.scala","*.sbt","*.scm","*.ts","*.mts","*.cts","*.tsx","*.py","*.php","*.phtml","*.php3","*.php4","*.php5","*.phps","*.phpt","*.sol","*.lua","*.rb","*.ex","*.exs","*.nix","*.sv","*.svh","*.md","*.hcl","*.tf","*.tfvars","*.ml","*.mli","*.hs","*.mk","Makefile","GNUmakefile","*.bzl","*.bxl","*.bazel","*.star","*.sky","BUILD","WORKSPACE","BUCK","PACKAGE","*.cmake","CMakeLists.txt","*.f","*.for","*.f90","*.R","*.r",".Rprofile","requirements.txt","requirements-dev.txt","requirements-docs.txt","requirements-test.txt","*.sh","*.bash","PKGBUILD","*.gleam","*.erl","*.hrl","*.escript","*.m","*.qml")
MARK = "<!-- merge-train -->"

def _g(d, *a, timeout=900):
    r = landing_state.run_git(d, *a, timeout=timeout, config=("user.name=swarm-train", "user.email=swarm@localhost"))
    if r is None: return 124, "git unavailable or timed out"
    return r.returncode, (r.stdout + r.stderr).strip()

def git(d, *a):
    rc, out = _g(d, *a)
    return out if rc == 0 else ""

def _state(root):
    d = landing_state.json_read(root / "train.json", {})
    if not isinstance(d, dict): d = {}
    d.setdefault("branches", {}); d.setdefault("merged_today", {"date": "", "branches": []})
    return d

def _save(root, st):
    landing_state.json_write(root / "train.json", st)

def _set(st, branch, **kw):
    st["branches"].setdefault(branch, {}).update(kw)

def _main_ref(repo):
    return next((b for b in ("main", "master") if git(repo, "rev-parse", "--verify", "-q", b)), _rd.base_of(repo))

_UP = {}   # repo -> upstream ref, one fetch per tick

def _upstream(repo):
    """origin's default branch, freshly fetched: the base of a PR-only repo's train branch ("" without an origin)."""
    if repo in _UP: return _UP[repo]
    head = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or next(
        (f"origin/{b}" for b in ("main", "master") if git(repo, "rev-parse", "--verify", "-q", f"origin/{b}")), "")
    if head: _g(repo, "fetch", "-q", "origin", head.split("/", 1)[1], timeout=120)   # offline: the cached ref serves
    _UP[repo] = head
    return head

def _fork(repo, branch, upstream):
    """Where the branch left local main or origin, whichever is nearer its tip: unpushed main commits stay out of the PR."""
    bases = [b for b in (git(repo, "merge-base", m, branch) for m in (_main_ref(repo), upstream)) if b]
    return min(bases, key=lambda b: int(git(repo, "rev-list", "--count", f"{b}..{branch}") or 0)) if bases else upstream

REPORT_PATTERN = r"(^|/)(RV\d?[-_][^/]*|REVIEW(?:[-_][^/]*)?|(?:LAND[-_])?REPORT[^/]*|AUDIT-[^/]*)\.md$|(^|/)review\.notes(\.md)?$|^reports/[^/]*\.md$|(^|/)docs/audit/FINDINGS[^/]*\.md$|^out/(log|[^/]*report[^/]*|rv\d?[-_][^/]*\.log|review[^/]*\.log)$"

REPORT_FILE = re.compile(REPORT_PATTERN, re.I)   # a report unless the build changed the file

_REPORT_NOTE = re.compile(REPORT_PATTERN, re.I)  # canonical notes classifier, not monkeypatched with REPORT_FILE

def _report_only_branch(repo, branch, main=None):
    """True when the branch's diff against main changes only report/notes files: no review needed."""
    main = main or _rd.base_of(repo)
    files = [f for f in git(repo, "diff", "--no-renames", "--name-only", f"{main}...{branch}").splitlines() if f]
    return bool(files) and all(REPORT_FILE.search(f) for f in files)

def _prep_repo(repo):
    """Once per repo per tick: rerere on, language-scoped mergiraf attributes, and the checksum-verified driver when git supports it."""
    for k in ("rerere.enabled", "rerere.autoupdate"): _g(repo, "config", k, "true")
    gd = pathlib.Path(git(repo, "rev-parse", "--git-common-dir") or ".git"); gd = gd if gd.is_absolute() else pathlib.Path(repo) / gd
    att = gd / "info" / "attributes"; t = att.read_text() if att.exists() else ""
    keep = [l for l in t.splitlines() if l != "* merge=mergiraf"]   # the old catch-all line this train wrote
    want = keep + [x for x in (f"{g} merge=mergiraf" for g in MERGIRAF_GLOBS) if x not in keep]
    if want != t.splitlines():
        att.parent.mkdir(parents=True, exist_ok=True); att.write_text("\n".join(want) + "\n")
    # mergiraf's conflict fallback calls `git merge-file --diff-algorithm=histogram` (needs git >= 2.44); without it rerere replay fails
    r = subprocess.run(["git", "merge-file", "--diff-algorithm=histogram", os.devnull, os.devnull, os.devnull], capture_output=True, text=True)
    exe = _mergiraf_exe()
    if not exe or "unknown option" in r.stdout + r.stderr: return False
    _g(repo, "config", "merge.mergiraf.name", "mergiraf")
    _g(repo, "config", "merge.mergiraf.driver", f"{exe} merge --git %O %A %B -s %S -x %X -y %Y -p %P")
    return True

def _base_all(tid):
    """Base id with every round suffix (-rN, -cont, -retry, -rq) stripped."""
    return re.sub(r"(?:-r\d+|-cont|-retry|-rq)+$", "", tid)

def _worked_bases(root):
    """Base ids with committed work recorded earlier: an ok STATUS row with commits>=1, or a patch in out/."""
    ids = set()
    for r in history.rows(history.status_file(root)):
        if r.status == "ok" and re.search(r"commits=[1-9]\d*", r.detail or ""):
            ids.add(_base_all(r.job_id))
    try:
        for p in (root / "out").glob("*.patch"): ids.add(_base_all(p.stem))
    except OSError: pass
    return ids

def _landed_skip(root, repo, main, branch, job_tid):
    """True when this branch is already landed: merged into main (rev-list main..branch == 0) with the brief's
    committed work recorded earlier, or dropped per the landed ledger — an empty no-work branch is not landed."""
    worked = _base_all(job_tid) in _worked_bases(root)   # a resolver keeps its res-/rb- name in the work record
    if git(repo, "rev-parse", "-q", "--verify", branch) and git(repo, "rev-list", "--count", f"{main}..{branch}") == "0" and worked:
        return True
    names = proof.landed_set(root)
    empty_no_work = bool(git(repo, "rev-parse", "-q", "--verify", branch)) and git(repo, "rev-list", "--count", f"{main}..{branch}") == "0" and not worked
    return branch in names and not empty_no_work

def _dropped(root):
    return _rd.dropped_branches(root)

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

def _active_holds(entries, now):
    """RCA Rule 6: the holds that still stand, {realpath: {owner, why, until}}. A structured entry
    {repo, owner, until, why} lapses once now > until, so an expired hold never blocks the train;
    a plain repo name (legacy) is held until the operator clears it."""
    if isinstance(entries, dict):   # a single structured entry, or a legacy {repo: why} mapping
        entries = [entries] if entries and {"repo", "owner", "until", "why"} & set(entries) else [
            {**v, "repo": v.get("repo") or k} if isinstance(v, dict) else {"repo": k, "why": v if isinstance(v, str) else ""}
            for k, v in entries.items()]
    out = {}
    for e in entries or []:
        repo = owner = why = ""
        until = None
        if isinstance(e, dict):
            repo = str(e.get("repo") or "")
            owner = str(e.get("owner") or "operator")
            why = str(e.get("why") or "")
            until = _until_ts(e.get("until"))
        elif isinstance(e, str):
            repo = e
        repo = repo.strip()
        if not repo or (until is not None and now > until):
            continue
        out[os.path.realpath(os.path.expanduser(repo))] = {"owner": owner or "operator", "why": why.strip() or "held", "until": until}
    return out

def _undo_blocklist(root, repo=None):
    """Branches in the operator's undo list: reports/UNDO_BRANCHES_1223.txt under the state root or the repo.
    A missing file is an empty blocklist: nothing is refused on a guess."""
    names = set()
    bases = [pathlib.Path(root)]
    if repo:
        bases.append(pathlib.Path(repo))
    for base in bases:
        p = base / landing_state.UNDO_FILENAME
        if p.is_file():
            names |= landing_state.load_undo_blocklist(p)
    return names

def _proof(root, repo, branch, main):
    return proof.landed_proof(repo, branch, main, status_file=history.status_file(root))

def _append_landed(root, branch, repo=None, tip=None, main="main"):
    """Write the landed ledger only after landed_proof; False means the write was skipped and logged."""
    return proof.landed_add(root, branch, repo, main, tip=tip, status_file=history.status_file(root))

def _ready_rows(root, cfg):
    old = (_rd.ROOT, _rd.LANDED_F, _rd.LANDED)
    _rd.ROOT, _rd.LANDED_F, _rd.LANDED = root, proof.landed_file(root), proof.landed_set(root)
    try:
        dropped = _dropped(root)
        return [r for r in _rd.rows(_rd.listed_repos(cfg, root)) if r[1] not in dropped]
    finally: _rd.ROOT, _rd.LANDED_F, _rd.LANDED = old

def _ok_jobs(root):
    """Job ids with a finished ok row; unaudited WIP/failed branches are not train material."""
    return {r.job_id for r in history.rows(history.status_file(root)) if r.status == "ok"}

def _base_tid(tid):
    """The logical job a continuation belongs to; one logical branch series gets one review."""
    return re.sub(r"(-(?:cont|retry\d*|r\d+|t\d+|rq))+$", "", tid or "")

def _resolver_id(tid):
    """The brief that resolves this job's conflict. A resolver whose own branch conflicts is asked again under the same name, never res-res-...
    Only for naming: jobs may really be called res-x, so the prefix says nothing about whose verdict or review applies."""
    return "res-" + re.sub(r"^(?:res-)+", "", tid)

def _review_none(root, tid):
    """True when the brief for tid (or its logical base) carries `review: none`."""
    root = pathlib.Path(root)
    for bid in dict.fromkeys(x for x in (tid, _base_tid(tid)) if x):
        for d in ("done", "taken", "queue", "queue-merged", "queue-parked"):
            try: text = (root / d / f"{bid}.md").read_text(errors="replace")
            except OSError: continue
            for line in text.splitlines():
                if not line.strip(): continue
                m = re.match(r"([A-Za-z][\w-]*):[ \t]*(.*?)[ \t]*$", line)
                if not m or m[1].lower() not in _HEADER_KEYS: break
                if m[1].lower() == "review":
                    if m[2].strip().lower() == "none": return True
                    break
    return False

def _stale_base(repo, main, branch):
    rc, out = _g(repo, "diff", "--numstat", f"{main}...{branch}")
    if rc: return None
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or parts[0] == "-" or parts[1] == "-": continue
        add, dele, path = int(parts[0]), int(parts[1]), parts[2]
        net = max(0, dele - add)
        rc2, show = _g(repo, "show", f"{main}:{path}")
        existing = len(show.splitlines()) if rc2 == 0 and show else 0
        if existing and net > 0.30 * existing: return f"{path} deletes {net}/{existing} lines"
    return None

RESTORED_MAX = 3   # this many files put back to an older main version is a roll-back, not a change

def _put_back(repo, main, train):
    """Files the train tree sets back to exactly what main held earlier: a branch on a wrong parent undoes landed work and still merges cleanly."""
    now = {}
    for l in git(repo, "diff-tree", "-r", "--no-renames", "--no-abbrev", main, train).splitlines():
        meta, path = l.split("\t", 1); f = meta.split()
        if f[4] == "M": now[path] = f[3]
    if len(now) < RESTORED_MAX: return []
    r = subprocess.run(["git", "-C", str(repo), "log", "-n400", "--first-parent", "-m", "--no-renames", "--no-abbrev", "--format=", "--raw", main], capture_output=True, text=True)
    old = set()
    for l in r.stdout.splitlines():
        if l.startswith(":"):
            meta, path = l.split("\t", 1); old.add((path, meta.split()[2]))
    return sorted(p for p, blob in now.items() if (p, blob) in old)

def _tree_gate(repo, main, candidate, train, base=None, exclude_work=False):
    """"" when the train tree is what a plain merge of candidate into main gives and undoes nothing on main; else why not, naming files.
    A merge that conflicts has no plain result: there the resolution and the tests decide."""
    rc, out = _merge_tree(repo, main, candidate, base)
    want = out.strip()
    if rc == 0 and want and want != git(repo, "rev-parse", f"{train}^{{tree}}"):
        diff = git(repo, "diff", "--name-only", want, train).splitlines()
        if exclude_work: diff = [f for f in diff if f != "work" and not f.startswith("work/")]
        if diff: return "train tree differs from a plain merge in: " + ", ".join(diff[:20])
    said = set(git(repo, "log", "--no-merges", "--grep=This reverts commit ", "--name-only", "--format=", f"{main}..{train}").splitlines())   # a git revert names its files
    back = [f for f in _put_back(repo, main, train) if f not in said]
    if len(back) >= RESTORED_MAX: return f"undoes landed work on main in {len(back)} files: " + ", ".join(back[:20])
    return ""

def _drop_swarm_work(root, repo, wt, train, tid):
    """Drop committed work/ paths from a swarm-repo train after saving report blobs outside git; '' or why it failed."""
    if os.path.realpath(repo) != os.path.realpath(root): return ""
    paths = git(repo, "ls-tree", "-r", "--name-only", train, "--", "work").splitlines()
    if not paths: return ""
    box = pathlib.Path(root) / "out" / "work-reports" / re.sub(r"[^A-Za-z0-9._-]", "_", tid or "job")
    for path in paths:
        if not REPORT_FILE.search(path): continue
        r = landing_state.run_git(repo, "show", f"{train}:{path}", text=False)
        if r is None or r.returncode: return f"work report {path} could not be read"
        parts = pathlib.PurePosixPath(path).parts
        if any(p in ("", ".", "..") for p in parts): return f"work report {path} has an unsafe path"
        try:
            dst = box.joinpath(*parts); dst.parent.mkdir(parents=True, exist_ok=True); dst.write_bytes(r.stdout)
        except OSError as e: return f"work report {path} could not be saved: {e}"
    rc, o = _g(wt, "rm", "-r", "-q", "--ignore-unmatch", "--", "work")
    if rc: return "git rm work failed: " + o[-80:]
    rc, o = _g(wt, "commit", "-q", "-m", "Drop committed swarm work files before landing")
    return "" if rc == 0 else "commit dropping work/ failed: " + o[-80:]

def _park(st, repo, main, branch, ref, is_pr, attempts, name, bought=None):
    """Park on the conflict the resolve was bought for (res_hash), so a main that changed it meanwhile gets a new one; else on that of ref, the ref the next tick compares."""
    _set(st, branch, state="parked", attempts=attempts, owner=name, note="conflict after 1 resolve",
         conflict_pair=None if bought else [git(repo, "rev-parse", ref), git(repo, "rev-parse", main)],
         conflict_hash=bought or _conflict_hash(repo, main, ref, _fork(repo, ref, main) if is_pr else None))

def _pin_dirt(repo, wt, main, paths):
    """Keep the train worktree's tracked edits and these untracked paths at refs/swarm-pin/<name>-<tree>; False when that fails.
    Not state.pin_dirty: that one refuses unmerged paths, a HEAD with no commit and submodules, which is what gets stuck here."""
    if os.path.realpath(git(wt, "rev-parse", "--show-toplevel")) != os.path.realpath(wt): return False   # a bare directory: git would answer for the checkout around it
    if _g(wt, "add", "-u")[0] or paths and _g(wt, "--literal-pathspecs", "add", "--", *paths)[0]: return False
    rc, tree = _g(wt, "write-tree")
    if rc: return False
    ref = f"refs/swarm-pin/{wt.name}-{tree[:12]}"   # the same dirt again is the same pin
    if git(repo, "rev-parse", "-q", "--verify", ref): return True
    rc, sha = _g(wt, "commit-tree", tree, "-p", git(wt, "rev-parse", "-q", "--verify", "HEAD") or git(repo, "rev-parse", main), "-m", f"left in {wt.name}")
    if rc or _g(repo, "update-ref", ref, sha)[0]: return False
    print(f"train: {wt.name} was dirty; kept at {ref}")
    return True

def _worktree(repo, wt, main, candidate=None):
    """The train's own worktree on main, clean. Dirt nobody will come back for is pinned and cleared: refusing it held a repo's branches for days."""
    if not wt.exists():
        wt.parent.mkdir(parents=True, exist_ok=True)
        rc, o = _g(repo, "worktree", "add", "-q", "--detach", str(wt), main)
        if rc: return "worktree add failed: " + o[-80:]
    d = pathlib.Path(git(wt, "rev-parse", "--git-dir")); gd = d if d.is_absolute() else pathlib.Path(wt) / d
    if (gd / "rebase-merge").exists() or (gd / "rebase-apply").exists(): _g(wt, "rebase", "--abort")
    if (gd / "MERGE_HEAD").exists(): _g(wt, "merge", "--abort")
    # a submodule checked out at another commit is no edit (the test command syncs it); a staged one is
    dirty = git(wt, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all") or git(wt, "diff", "--cached", "--name-only", "--ignore-submodules=none")
    untracked = {p for p in git(wt, "ls-files", "--others", "--exclude-standard", "-z").split("\0") if p}
    merged = set()
    if untracked:
        for ref in (main, *([candidate] if candidate else [])):
            merged.update(p for p in git(wt, "ls-tree", "-r", "--name-only", "-z", ref).split("\0") if p)
    if (dirty or untracked & merged) and not _pin_dirt(repo, wt, main, sorted(untracked & merged)): return "worktree dirty, and saving it failed"
    rc, o = _g(wt, "checkout", "-q", *(["-f"] if dirty or untracked & merged else []), "--detach", main)
    return "checkout: " + o[-80:] if rc else None

def _write_landing(root, results):
    p = root / "LANDING.md"; old = p.read_text(errors="replace") if p.exists() else "# Landing\n"
    base = old.split(MARK)[0].rstrip() + "\n"
    lines = ["", MARK, "## Merge train (rebase + test; auto repos merged --no-ff, others ready for owner PR)"]
    lines += [f"- {x}" for x in results]
    p.write_text(base + "\n".join(lines) + "\n")

def status_line(root=None, ready=None, cfg=None):
    root = pathlib.Path(root or ROOT)
    st = _state(root)
    today = time.strftime("%Y-%m-%d", time.gmtime()); brs = st.get("branches", {})
    resolving = sum(1 for v in brs.values() if v.get("state") == "resolving")
    have_cfg = cfg is not None
    if not have_cfg:
        try:
            cfg = _ROUTING_LOAD().get("landing", {}) or {}
            have_cfg = True
        except (Exception, SystemExit):
            cfg = {}
    try:
        auto = set(restack.auto_repos(cfg, root)) if have_cfg else set(st.get("auto_repos") or [os.path.realpath(root)])
    except Exception:
        auto = set(st.get("auto_repos") or [os.path.realpath(root)])
    review = turn = owner_pr = 0
    dropped = _dropped(root)
    brs = _rd.owned_rows(brs)
    local = tuple(os.path.realpath(os.path.expanduser(str(x))) + os.sep for x in ((cfg or {}).get("local_auto") or []))
    remotes = {}
    def in_auto(repo):   # local_auto: job repos under these dirs with no remote can never get an owner PR
        p = os.path.realpath(repo)
        if p in auto: return True
        if not p.startswith(local): return False
        if p not in remotes: remotes[p] = git(p, "remote")
        return not remotes[p]
    for branch, v in brs.items():
        if v.get("state") != "tested" or branch in dropped: continue
        vs = _tested_verdicts(root, branch, v)
        if "drop" in vs and "land" not in vs: continue
        land = "land" in vs or any(_review_none(root, t) for t in _tested_tids(branch, v))
        if not land:
            review += 1
        elif v.get("repo") and in_auto(v["repo"]):
            turn += 1
        else:
            owner_pr += 1
    try: share = re.search(r"^Tested owner-PR rows: (.*)", (root / "LAND_SHARE.md").read_text(errors="replace"), re.M)
    except OSError: share = None
    # land_share.tested() reads git for each row (18 s), so its last count is used: rows it found merged, dropped, skipped or report-only wait for nobody
    closed = max(0, owner_pr - sum(int(n) for n in re.findall(r"\bowner (?:needed|active) (\d+)", share[1]))) if share else 0
    owner_pr -= closed; tested = review + turn + owner_pr
    mt = st.get("merged_today", {}); merged = len(mt.get("branches", [])) if mt.get("date") == today else 0
    if ready is None:
        try:
            ready = landing_state.ready_count(root)
        except OSError:
            ready = 0
    return (f"train: READY {ready}, resolving {resolving}, tested {tested} "
            f"(awaiting review {review}, awaiting train turn {turn}, awaiting owner PR {owner_pr}), nothing to land {closed}, merged today {merged}")
