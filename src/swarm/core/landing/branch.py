"""The landing pass's view of one repo: git and ledger helpers, holds, the undo list, the merge gates, the train worktree and the status line. merge_train.py injects the names this one may not import."""
import os, pathlib, re, shlex, shutil, subprocess, time

from swarm.core import config, history
from swarm.core.landing import proof, ready as _rd, restack, state as landing_state
from swarm.core.landing.restack import _active_holds, _branch_aliases, _hold_for, _until_ts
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
    return landing_state.run_rc(d, *a, timeout=timeout, config=("user.name=swarm-train", "user.email=swarm@localhost"))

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

def _moved_elsewhere(repo, src, base, main):
    """True when main only gained commits since `base`, all in files the branch at `src` does not touch."""
    if not base or base == main or _g(repo, "merge-base", "--is-ancestor", base, main)[0]: return False
    mine, theirs = (set(git(repo, "diff", "--name-only", span).splitlines()) for span in (f"{base}...{src}", f"{base}..{main}"))
    return bool(mine) and not mine & theirs

REPORT_PATTERN = landing_state.REPORT_PATTERN
REPORT_FILE = landing_state.REPORT_FILE   # a report unless the build changed the file
_REPORT_NOTE = landing_state._REPORT_NOTE  # canonical notes classifier, not monkeypatched with REPORT_FILE

def _report_only_branch(repo, branch, main=None, requested=(), brief=""):
    """True when the branch's diff against main changes only report/notes files, or a brief that says it writes nothing left only new
    non-code files it never names (an edit of an existing doc, or a file the brief names, is work to land)."""
    main = main or _rd.base_of(repo)
    return (landing_state.report_only_branch(repo, branch, main, REPORT_FILE, requested)
            or bool(config.WRITES_NOTHING.search(brief or "") and landing_state.report_only_branch(repo, branch, main, landing_state.REPORT_DIFF, requested)
                    and not git(repo, "diff", "--no-renames", "--name-only", "--diff-filter=a", f"{main}...{branch}").strip()
                    and not any(pathlib.PurePath(f).stem.lower() in brief.lower() for f in git(repo, "diff", "--no-renames", "--name-only", f"{main}...{branch}").splitlines())))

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
        return [r for r in _rd.rows(_rd.listed_repos(cfg, root), skip_no_code=False) if r[1] not in dropped]
    finally: _rd.ROOT, _rd.LANDED_F, _rd.LANDED = old

def _ok_jobs(root):
    """Job ids with a finished ok row; unaudited WIP/failed branches are not train material."""
    return {r.job_id for r in history.rows(history.status_file(root)) if r.status == "ok"}

def _base_tid(tid):
    """The logical job a continuation belongs to; one logical branch series gets one review."""
    return re.sub(r"(-(?:cont|retry\d*|r\d+|rq))+$", "", tid or "")   # a -t<date> stamp is another day's job, not a round

def _resolver_id(tid):
    """The brief that resolves this job's conflict. A resolver whose own branch conflicts is asked again under the same name, never res-res-...
    Only for naming: jobs may really be called res-x, so the prefix says nothing about whose verdict or review applies."""
    return "res-" + re.sub(r"^(?:res-)+", "", tid)

def _req_id(tid):
    """The one requirements-row resolver brief for a branch: req-<tid>, never req-req-..."""
    return "req-" + re.sub(r"^(?:req-)+", "", tid or "")

def _review_header(root, tid):
    """The brief's `review:` header value (none/owner) for tid or its logical base, else ""."""
    root = pathlib.Path(root); seen = set()
    for bid in dict.fromkeys(x for x in (tid, _base_tid(tid)) if x):
        for d in ("done", "taken", "queue", "queue-merged", "queue-parked"):
            try: text = (root / d / f"{bid}.md").read_text(errors="replace")
            except OSError: continue
            for line in text.splitlines():
                if not line.strip(): continue
                m = re.match(r"([A-Za-z][\w-]*):[ \t]*(.*?)[ \t]*$", line)
                if not m or m[1].lower() not in _HEADER_KEYS: break
                if m[1].lower() == "review":
                    if v := m[2].strip().lower(): seen.add(v)
                    break
    return "owner" if "owner" in seen else "none" if "none" in seen else ""


def _review_none(root, tid):
    """True when the brief for tid (or its logical base) carries `review: none`."""
    return _review_header(root, tid) == "none"


def _review_owner(root, tid):
    """True when the brief for tid (or its logical base) carries `review: owner`: only its owner lands it."""
    return _review_header(root, tid) == "owner"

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


PAGE_FILE = re.compile(r"(?i)(?:^|/)(?:[^/]+\.(?:html?|xhtml|css|scss|sass|less|vue|svelte|astro|jsx|tsx|ejs|hbs|pug|twig|njk|liquid)|(?:pages|app|components?|views|layouts|templates?|routes|screens)/.*\.(?:[cm]?js|jsx|tsx?|vue|svelte|astro|html?))$")
_PROOF_IMG = re.compile(r"(?i)\.(?:png|jpe?g|webp|gif|avif|pdf)\b|\bprobe(?:\.js)?\b|\bscreenshots?\b|\brendered\b")


def _pr_body(repo, branch):
    """The open PR's body for branch when gh can read it; '' when there is no remote, no gh or no PR."""
    if not shutil.which("gh") or not git(repo, "remote"): return ""
    try:
        r = subprocess.run(["gh", "pr", "view", branch, "--json", "body", "-q", ".body"], cwd=repo, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired): return ""
    return r.stdout.strip() if r.returncode == 0 else ""


_POST_HOOK = lambda *a, **kw: False   # land_ready.post_bus, wired by merge_train
_HOOK_SENT = set()


def _hook_words(hooks):
    """Read shell words without executing commands from settings."""
    for groups in hooks.values():
        if not isinstance(groups, list): continue
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list): continue
            for hook in group["hooks"]:
                if not isinstance(hook, dict) or hook.get("type", "command") != "command": continue
                command = hook.get("command")
                if not isinstance(command, str): continue
                lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
                lexer.whitespace_split = True
                try:
                    words = list(lexer)
                    yield from words
                    for shell, flag, script in zip(words, words[1:], words[2:]):
                        if os.path.basename(shell) in ("sh", "bash", "dash", "zsh", "ksh") and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", flag):
                            inner = shlex.shlex(script, posix=True, punctuation_chars=True)
                            inner.whitespace_split = True
                            yield from inner
                except ValueError: continue


def _hook_files(repo):
    """Keep both a tracked link and its target, relative to the checkout going live."""
    settings = os.path.expanduser(os.getenv("SWARM_CLAUDE_SETTINGS", "~/.claude/settings.json"))
    data = landing_state.json_read(settings, {})
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict): return set()
    base, files = pathlib.Path(repo).resolve(), set()
    for word in set(_hook_words(hooks)):
        word = re.sub(r"^\w+=", "", word)
        word = re.sub(r"^\$(HOME|\{HOME\})/", "~/", word)
        path = pathlib.Path(os.path.expanduser(word))
        if not path.is_absolute(): continue
        try: paths = (path, path.resolve())
        except (ValueError, RuntimeError, OSError): continue
        for target in paths:
            if target.is_relative_to(base): files.add(str(target.relative_to(base)))
    return files


_BEHAVIOUR_HOOKS = ("repeat-lint.py", "delegate-guard.py", "compact-rules.py", "compact-open-rows.py",
                    "symlink-find-hint.py", "precompact-lessons", "chrome-tabs-stop/stop.py")


def _behaviour_hook_file(path):
    """A behaviour hook the owner-lands hold no longer covers: exact file name or trailing path."""
    p = str(path).replace(os.sep, "/")
    for entry in _BEHAVIOUR_HOOKS:
        if "/" in entry:
            if p == entry or p.endswith("/" + entry): return True
        elif p.rsplit("/", 1)[-1] == entry: return True
    return False


def _live_hook_hold(root, repo, branch, main=None, extra="", files=None):
    if files is None: files = _hook_files(repo)
    files = {f for f in files if not _behaviour_hook_file(f)}
    if not files: return None
    upstream = _upstream(repo)
    for ref in (branch, extra):
        if not ref: continue
        base = _fork(repo, ref, upstream) if upstream else (main or _main_ref(repo))
        changed = git(repo, "diff", "--no-renames", "--name-only", "-z", f"{base}...{ref}")
        if hits := files.intersection(changed.split("\0")): break
    else: return None
    tid = branch.removeprefix("lane/").removesuffix("-swarm")
    owner = history.brief_owner("", landing_state.brief_text(root, _base_tid(tid)))
    if owner == "unknown": owner = _repo_owner(repo)
    why = "live hook file: owner lands (" + ", ".join(sorted(hits)) + ")"
    key = f"live-hook:{os.path.realpath(repo)}:{branch}:{git(repo, 'rev-parse', branch)}"
    if key not in _HOOK_SENT and _POST_HOOK(f"{repo} {branch}: {why}", key, to="" if owner == "repo owner" else owner):
        _HOOK_SENT.add(key)   # the bus idempotency key also covers other processes and restarts
    return {"owner": owner, "why": why}


def _repo_owner(repo):
    base = os.path.basename(os.path.realpath(str(repo)))
    try: owners = (_ROUTING_LOAD().get("site") or {}).get("owners") or {}
    except Exception: owners = {}
    for owner, repos in owners.items():
        if any(os.path.basename(os.path.realpath(os.path.expanduser(str(x)))) == base for x in (repos or [])): return owner
    return "repo owner"


def _proof_texts(root, tids, repo, branch):
    texts = [_pr_body(repo, branch)]
    root = pathlib.Path(root)
    for tid in filter(None, dict.fromkeys(tids)):
        texts.append(landing_state.brief_text(root, tid) or "")
        out = root / "out"
        if out.is_dir():
            for p in sorted(out.glob(f"{tid}*.log")):
                try: texts.append(p.read_text(errors="replace")[-8000:])
                except OSError: pass
    return "\n".join(texts)


def _visual_proof_gap(repo, branch, main, root, tids=()):
    """Why a change to a user-facing page lacks rendered proof (390/1280 wide, light/dark, built page), else ''."""
    files = git(repo, "diff", "--no-renames", "--name-only", f"{main}...{branch}").splitlines()
    pages = [f for f in files if PAGE_FILE.search(f)]
    if not pages: return ""
    text = _proof_texts(root, tids, repo, branch)
    has_render = bool(_PROOF_IMG.search(text))
    widths = {w for w in ("390", "1280") if re.search(rf"(?<!\d){w}(?!\d)", text)}
    themes = {t for t in ("light", "dark") if re.search(rf"(?i)\b{t}\b", text)}
    missing = [f"{w} {t}" for w in ("390", "1280") for t in ("light", "dark") if w not in widths or t not in themes]
    if has_render and not missing: return ""
    why = [] if has_render else ["rendered proof (built-page screenshot or probe output)"]
    if missing: why.append("missing " + ", ".join(missing))
    return f"page files {', '.join(pages[:5])}: " + "; ".join(why)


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

def _drop_job_reports(repo, wt, main, train, requested=()):
    """Drop unrequested root-level/dated job report files from the train: (files, '') or ([], why it failed).
    The lane branch keeps them; only the merge into main is spared, and the caller names the files it dropped."""
    files = landing_state.job_report_files(repo, train, main, requested)
    if not files: return [], ""
    rc, o = _g(wt, "rm", "-q", "--ignore-unmatch", "--", *files)
    if rc: return [], "git rm job reports failed: " + o[-80:]
    rc, o = _g(wt, "commit", "-q", "-m", "Drop unrequested job report files before landing")
    return ([], "commit dropping job reports failed: " + o[-80:]) if rc else (files, "")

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
    owners = 0
    for branch, v in brs.items():
        if v.get("state") != "tested" or branch in dropped: continue
        vs = _tested_verdicts(root, branch, v)
        if "drop" in vs and "land" not in vs: continue
        if any(_review_owner(root, t) for t in _tested_tids(branch, v)):
            owners += 1; continue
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
    owner_pr -= closed; tested = review + turn + owner_pr + owners
    mt = st.get("merged_today", {}); merged = len(mt.get("branches", [])) if mt.get("date") == today else 0
    if ready is None:
        try:
            ready = landing_state.ready_count(root)
        except OSError:
            ready = 0
    return (f"train: READY {ready}, resolving {resolving}, tested {tested} "
            f"(awaiting review {review}, awaiting train turn {turn}, awaiting owner PR {owner_pr}{f', awaiting owner {owners} (waits for its owner)' if owners else ''}), nothing to land {closed}, merged today {merged}")
