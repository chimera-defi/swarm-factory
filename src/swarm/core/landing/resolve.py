"""Merge-train conflicts and resolver briefs: merge-tree probes, the commands a resolver runs, the conflict and review-fix briefs, and the resolver lifecycle. swarm.app injects the names this one may not import and forwards every moved name back."""
import hashlib, os, pathlib, re, shlex, shutil, subprocess, time
from swarm.core import config as _config, derived as _derived, history, settings as _settings
from swarm.core.landing import proof, ready, state as landing_state
from swarm.core.paths import job_of

# Set by swarm.app; each default keeps this module importable and testable on its own.
_CFG = ("user.name=swarm-train", "user.email=swarm@localhost")
REPORT_FILE, _REPORT_NOTE = re.compile(r"$^"), re.compile(r"$^")      # branch.REPORT_FILE, ._REPORT_NOTE
_FORK, _BASE_TID = (lambda repo, branch, upstream: ""), (lambda tid: tid or "")                   # branch._fork, ._base_tid
_PARSE_WHY, _REJECTED = (lambda text: ("", "")), (lambda root: set())                             # drop_record.parse_why, .rejected_branches
_VALIDATE_WHY, _APPEND_DROPPED = (lambda *a: (False, "", "", "")), (lambda *a, **k: None)         # drop_record.validate_why, .append_dropped
_MGF_SHA = {}   # mergiraf binary -> its checksum
RESOLVER_PREFIXES = ("rb-", "rbb-", "res-", "resb-", "req-"); RESOLVER_QUEUE_GRACE_S = 600   # an unstarted queued resolver holds the repo slot at most 10 min
RESOLVER_REPO_MAX = 3   # live resolvers per repo, side by side only while their conflicting files do not overlap
_ROUTING_LOAD = _config.load   # swarm.app points this at the live routing loader

def _run(repo, *a, timeout=900):
    return landing_state.run_rc(repo, *a, timeout=timeout, config=_CFG)

def _git(repo, *a):
    """Use the train identity and keep combined output on success."""
    return landing_state.git_str(repo, *a, timeout=900, config=_CFG, combine=True)

def _mergiraf_exe():
    """Verified mergiraf command (quoted if off PATH), or "" when missing or its checksum is not one of landing.mergiraf_sha256 (none listed: any)."""
    on_path = shutil.which("mergiraf"); mgf = pathlib.Path(on_path or _config.site_path("mergiraf_bin"))
    if not mgf.is_file(): return ""
    if mgf not in _MGF_SHA:
        try: _MGF_SHA[mgf] = hashlib.sha256(mgf.read_bytes()).hexdigest()
        except OSError: _MGF_SHA[mgf] = ""
        if _MGF_SHA[mgf] and not _mergiraf_ok(mgf): print(f"mergiraf at {mgf} is not used: its sha256 {_MGF_SHA[mgf]} is not in landing.mergiraf_sha256", flush=True)
    return ("mergiraf" if on_path else shlex.quote(str(mgf))) if _mergiraf_ok(mgf) else ""

def _mergiraf_ok(mgf):
    pins = _settings.get("landing.mergiraf_sha256")
    return bool(_MGF_SHA[mgf]) and (not pins or _MGF_SHA[mgf] in pins)

def _merge_tree(repo, main, branch, base=None):
    return landing_state.merge_tree(repo, main, branch, base=base, messages=False, timeout=300, fail=99)

_CONFLICTS = {}   # (repo, main sha, branch sha, base sha) -> conflict count; a merge-tree answer is a function of those shas

def _conflict_key(repo, main, branch, base=None):
    return (str(repo), _git(repo, "rev-parse", "--verify", "-q", main), _git(repo, "rev-parse", "--verify", "-q", branch), _git(repo, "rev-parse", "--verify", "-q", base) if base else "")

def _conflict_count(repo, main, branch, base=None):
    key = _conflict_key(repo, main, branch, base)
    if key in _CONFLICTS: return _CONFLICTS[key]
    rc, out = _merge_tree(repo, main, branch, base)
    n = 0 if rc == 0 else len([l for l in out.splitlines()[1:] if l.strip()]) or 1
    if rc != 99 and all(key[1:3]) and (key[3] or not base):   # 99: merge-tree could not run or timed out, which is no answer to keep
        if len(_CONFLICTS) >= 4096: _CONFLICTS.clear()
        _CONFLICTS[key] = n
    return n

def _conflict_count_cached(repo, main, branch, base=None):
    """Conflict count from cache only: unknown counts as 0 so sort skips a merge-tree; the actual merge/stack probe still finds conflicts."""
    return _CONFLICTS.get(_conflict_key(repo, main, branch, base), 0)

def _conflict_hash(repo, main, branch, base=None):
    """The conflicted stage entries (mode, oid, stage, path): an unrelated main move leaves them alone."""
    seen = _merge_tree(repo, main, branch, base)[1].splitlines()[1:]
    if not seen:   # only an inner commit conflicts: the branch tip and main's copy of every file its commits touch
        files = sorted(set(_git(repo, "log", "--format=", "--name-only", f"{base or main}..{branch}").split("\n")) - {""})
        seen = [_git(repo, "rev-parse", branch), _git(repo, "ls-tree", main, "--", *files) if files else ""]
    return "2:" + hashlib.sha1("\n".join(seen).encode()).hexdigest()[:16]

def _how(repo, branch, main, base):
    """What a resolver runs to bring the branch onto main. A branch with merge commits is never rebased: that drops the resolutions in them."""
    joins = _git(repo, "rev-list", "--merges", "-n1", f"{base or main}..{branch}")
    if not joins and not base: return f"On your worktree rebase {branch} onto {main}. "
    own = 'b=$(git branch --show-current) && [ "${b#lane/}" != "$b" ] && git checkout -B "$b"'
    if not base: run, then = f"{own} {branch} && git merge --no-ff {main}", ""
    elif joins: run, then = f"{own} {main} && git diff --binary {base} {branch} | git apply --3way --index", "Resolve and commit as one commit. "
    else: run, then = f"{own} {main} && git rev-list --reverse --no-merges {base}..{branch} | git cherry-pick --stdin", "After each conflict: git cherry-pick --continue. "
    why = f"{branch} holds merge commits: a rebase would lose the resolutions in them, so do not rebase. " if joins else ""
    keep = f"Commits before {base} must not come along; do not check out or move {branch}. " if base else ""
    return f"{why}Run exactly, on your own branch:\n    {run}\n{then}{keep}"

def _rebase_fresh_brief(repo, branch, main, stale, base=None, owner="unknown", review="none"):
    text = (f"cwd: {repo}\nlane: any\npri: 7\nreview: {review}\n"
            f"rebase on fresh main: resolve conflicts of {branch} onto {main}, keep both intents, run the repo's tests\n"
            f"{_how(repo, branch, main, base)}It was refused stale-base ({stale}). "
            "Keep both sides' intent, run the repo's tests and commit on your branch so the result sits on your own HEAD. "
            "Do not force-push or reset --hard.\nLast line: REPORT: sha, files resolved, test result.\n")
    return history.with_by(text, f"merge_train:{owner}")

def _had_brief(root, bid):
    return any(re.fullmatch(re.escape(bid) + r"(-[0-9a-f]{6})?\.md", p.name) for d in ("done", "queue-merged") for p in (root / d).glob(bid + "*.md"))

def _dropped_landed(root, bid):
    """True once brief bid (or its -<sha6> repeat, or the base whose -<sha6> repeat it is) was dropped as landed."""
    pats = [re.compile(re.escape(bid) + r"(?:-[0-9a-f]{6})?$")]
    m = re.fullmatch(r"(.*)-[0-9a-f]{6}", bid)
    if m: pats.append(re.compile(re.escape(m[1]) + r"(?:-[0-9a-f]{6})?$"))
    for r in history.rows(history.status_file(root)):
        if any(p.fullmatch(r.job_id or "") for p in pats) and r.status == "dropped" and _PARSE_WHY(r.detail)[0] == "landed": return True
    for c in landing_state.tsv_rows(root / "dropped.tsv"):
        br = c[0] if c else ""
        if len(c) > 1 and br.startswith("lane/") and br.endswith("-swarm") and any(p.fullmatch(br[5:-6]) for p in pats) and _PARSE_WHY(c[1])[0] == "landed": return True
    return False

def _conflict_text(wt, files):
    chunks = []
    for f in files:
        try: txt = (pathlib.Path(wt) / f).read_text(errors="replace")
        except OSError: continue
        blocks = re.findall(r"<<<<<<<.*?>>>>>>>[^\n]*", txt, re.S)
        chunks.append(f"--- {f}\n" + ("\n".join(blocks)[:3000] if blocks else txt[:1000]))
    return "\n".join(chunks)[:5000]

_brief_text = landing_state.brief_text

def _task_text(root, tid):
    if text := _brief_text(root, tid):
        lines = text.splitlines(); i = 0
        while i < len(lines) and re.match(r"^\w+:\s", lines[i]): i += 1
        return "\n".join(lines[i:]).strip()[:1500]
    return "(original brief not found)"

def _main_intent(repo, main, branch, files):
    mb = _git(repo, "merge-base", main, branch)
    return _git(repo, "log", "--format=%s", f"{mb}..{main}", "--", *files)[:1200] if mb and files else ""

def _enqueue(root, rid, text):
    (root / "queue").mkdir(exist_ok=True)
    if any((root / d / f"{rid}.md").exists() for d in ("queue", "taken", "queue-merged")): return False
    p = root / "queue" / f"{rid}.md"; tmp = p.with_name("." + p.name + ".tmp")
    tmp.write_text(_derived.mark_derived(root, rid, text, _ROUTING_LOAD())); tmp.replace(p)
    return True

def _queue_resolve(root, wt, tid, branch, rid, files, hunks, task, intent, attempts, dry, how="", review="none"):
    text = (f"cwd: {wt}\nlane: any\npri: 7\nparallel: yes\nreview: {review}\n"
            f"Resolve the rebase conflict of {branch} onto main (merge train, attempt {attempts}/1).\n{how}"
            f"Branch intent (brief {tid}):\n{task}\n"
            f"Main-side intent (commits on main):\n{intent or '(see git log)'}\n"
            f"Conflicting files: {', '.join(files)}\n{hunks}\n"
            + ("" if how else f"In your worktree merge {branch} into your branch, ") + "Resolve the conflicts keeping both sides' intent, "
            "run the repo's tests and commit. Do not force-push or reset --hard.\nLast line: REPORT: sha, files resolved, test result.\n")
    return False if dry else _enqueue(root, rid, history.with_by(text, f"merge_train:{history.brief_owner(tid, _brief_text(root, tid))}"))

def _queue_rv_resolve(root, wt, tid, branch, candidate, rid, why, reviews, task, attempts, dry, review="none"):
    rvs = ", ".join(br for br, _ in reviews) or "the review branch"
    text = (f"cwd: {wt}\nlane: any\npri: 7\nparallel: yes\nreview: {review}\n"
            f"Resolve the review-fix conflict of {branch} (merge train, attempt {attempts}/1).\n{why}\n"
            f"Review branch: {rvs}\nBranch intent (brief {tid}):\n{task}\n"
            f"In your worktree merge {branch} into your branch, apply the review fix from {rvs} (report files stay out), "
            "resolve the conflicts keeping both sides' intent, run the repo's tests and commit on your branch so the result sits on your own HEAD. "
            "Do not force-push or reset --hard.\nLast line: REPORT: sha, files resolved, test result.\n")
    return False if dry else _enqueue(root, rid, history.with_by(text, f"merge_train:{history.brief_owner(tid, _brief_text(root, tid))}"))

def _brief_cwd(text):
    m = re.search(r"(?m)^cwd:[ \t]*(.+?)[ \t]*$", text or "")
    return os.path.expanduser(m.group(1).strip()) if m else ""

def _resolver_targets(text, stem):
    """(branches, task ids) a resolver brief was bought for, from its own wording (single or batched)."""
    text = text or ""
    branches = {m[1].rstrip(".,;:)") for m in re.finditer(r"(?i)\bconflicts?\s+of\s+(\S+)", text)}
    branches |= {m[1] for m in re.finditer(r"(?m)^\s*\d+\.\s+(\S+)\s+onto\s+\S+", text)}
    raw = {m[1] for m in re.finditer(r"(?m)^##\s+\d+\.\s+(\S+)", text)}
    raw |= {m[1].strip() for m in re.finditer(r"Branch intent \(brief ([^)]+)\)", text)}
    if stem.startswith(("res-", "req-")): raw.add(landing_state.resolver_tid(stem))
    tids = {landing_state.norm_tid(t) for t in raw if t}
    branches = {b for b in branches if b}
    named = {landing_state.norm_tid(b.removeprefix("lane/").removesuffix("-swarm")) for b in branches if b.startswith("lane/")}
    branches |= {f"lane/{t}-swarm" for t in tids if t not in named}
    return branches, tids

def _resolver_target_state(root, cwd, branches, tids):
    """('landed', target, sha) or ('dropped', target, '') ONLY when EVERY target in the resolver brief is resolved."""
    root = pathlib.Path(root)
    if not branches and not tids: return None
    norm = landing_state.norm_tid
    last = {norm(_BASE_TID(r.job_id)): r for r in history.rows(history.status_file(root)) if r.job_id}
    dropped_raw = ready.dropped_branches(root) | set(_REJECTED(root))
    dropped = dropped_raw | {norm(x) for x in dropped_raw}
    landed_raw = proof.landed_set(root)
    landed = landed_raw | {norm(x) for x in landed_raw}
    is_git = bool(cwd) and _run(cwd, "rev-parse", "--show-toplevel")[0] == 0
    main = ready.base_of(cwd) if is_git else ""
    first = None
    for item in sorted(branches or tids):
        tid = item.removeprefix("lane/").removesuffix("-swarm") if branches else item
        c = last.get(norm(_BASE_TID(tid)))
        if item in dropped or norm(item) in dropped or (c and (c.status == "dropped" or c.status.startswith("drop"))):
            first = first or ("dropped", item, ""); continue
        if branches:
            tip = _git(cwd, "rev-parse", "--verify", "-q", item) if is_git else ""
            main_ref = _git(cwd, "rev-parse", main) if is_git and main else ""
            if item in landed or norm(item) in landed or (is_git and main and proof.landed_proof(cwd, item, main, status_file=history.status_file(root))[0]):
                first = first or ("landed", item, tip or main_ref); continue
        return None   # at least one target in this brief is still open
    return first

def _drop_queued_brief(root, p, why, branches):
    root = pathlib.Path(root); cwd = _brief_cwd(p.read_text(errors="replace"))
    own = [f"lane/{p.stem}-swarm"]
    ok = _VALIDATE_WHY(why, cwd or ".", own)[0]
    if not ok:
        why = f"operator: target already landed or dropped ({p.stem})"; ok = _VALIDATE_WHY(why, cwd or ".", own)[0]
    if not ok: return False
    d = root / "done"; d.mkdir(exist_ok=True); dst = d / p.name
    if dst.exists(): dst = d / f"{p.stem}.dropped-{int(time.time())}.md"
    try: p.rename(dst)
    except OSError: return False
    history.append(history.status_file(root), history.ts_stamp(), p.stem, "-", "dropped", why)
    for b in own: _APPEND_DROPPED(root, [b], why)
    return True

def _brief_files(text):
    """The conflicting files a resolver brief names ('Conflicting files:'); empty when it names none."""
    m = re.search(r"(?m)^Conflicting files:[ \t]*(.+?)[ \t]*$", text or "")
    return {f.strip() for f in m[1].split(",") if f.strip()} if m else set()

def _resolver_live(root, repo, name, queued=False, *, files=None, now=None, grace_s=RESOLVER_QUEUE_GRACE_S, limit=RESOLVER_REPO_MAX):
    """True when a new resolver for this repo must wait: a resolver brief (rb/rbb/res/resb) for it runs in taken/, or a freshly queued one (<grace_s) for an open target counts when queued.
    With files, several may run side by side while there are fewer than limit and none of them names a file in files; without files, any live one holds the repo."""
    root = pathlib.Path(root); now = time.time() if now is None else now
    wt = str(root / "work" / f"train-{name}"); real = os.path.realpath(str(repo))
    def mine(cwd):
        rc = os.path.realpath(cwd)
        return rc == real or rc == os.path.realpath(wt) or cwd.startswith(wt + os.sep)
    live, qd = [], root / "queue"
    if qd.is_dir():
        for p in list(qd.glob("*.md")):
            if not p.stem.startswith(RESOLVER_PREFIXES): continue
            try: text = p.read_text(errors="replace")
            except OSError: continue
            cwd = _brief_cwd(text)
            if not cwd or not mine(cwd): continue
            branches, tids = _resolver_targets(text, p.stem)
            if state := _resolver_target_state(root, cwd, branches, tids):
                kind, target, sha = state
                _drop_queued_brief(root, p, f"landed:{sha}" if kind == "landed" and sha else f"operator: target {target} already {kind}", branches)
                continue
            try: age = now - p.stat().st_mtime
            except OSError: age = grace_s
            if queued and age < grace_s: live.append(_brief_files(text))
    td = root / "taken"
    if td.is_dir():
        for p in td.glob("*.md"):
            if not p.stem.startswith(RESOLVER_PREFIXES): continue
            try: text = p.read_text(errors="replace")
            except OSError: continue   # it finished between the listing and the read
            cwd = _brief_cwd(text)
            if cwd and mine(cwd): live.append(_brief_files(text))
    if files is None: return bool(live)
    files = set(files)
    return len(live) >= limit or any(not files or not o or not files.isdisjoint(o) for o in live)

def _brief_done(root, rid):
    root = pathlib.Path(root); stem = _BASE_TID(rid)
    pat = re.compile(re.escape(stem) + r"(?:-(?:cont|retry\d*|r\d+|rq|[0-9a-f]{6}))*\.md")
    if any(pat.fullmatch(p.name) for d in ("queue", "taken") for p in (root / d).glob(stem + "*.md")): return False   # still in flight
    if any(pat.fullmatch(p.name) for p in (root / "done").glob(stem + "*.md")): return True
    # groom batched this brief: it moved to queue-merged/ and its carrier batch is the thing that runs and finishes
    if any(pat.fullmatch(p.name) for p in (root / "queue-merged").glob(stem + "*.md")):
        carrier = next((c[0] for c in landing_state.tsv_rows(root / "queue-merged" / "INDEX.tsv") if len(c) > 1 and pat.fullmatch(c[1] + ".md")), "")
        if not carrier: return True
        if carrier != rid: return _brief_done(root, carrier)
    last = None
    for r in history.rows(history.status_file(root)):
        if _BASE_TID(r.job_id) == stem: last = r
    return bool(last and (last.status in ("ok", "reviewed", "no-change", "stopped") or last.status.startswith("fail")))

def _touched(note):
    marker = "touches files the build did not:"
    return [x.strip() for x in note.split(marker, 1)[1].split(",") if x.strip()] if marker in note else None

def _report_only_rv_conflict(note):
    files = _touched(note)
    return bool(files) and all(REPORT_FILE.search(f) for f in files)

def _rv_conflict_needs_resolve(why):
    """A real review fix that cannot be applied or touches files outside the build needs one resolver."""
    if "does not apply" in why: return True
    files = _touched(why)
    return files is not None and not (files and all(_REPORT_NOTE.search(f) for f in files))

def _review_refs(repo, root, job_tid):
    """(branch, sha, stem, prefix) of every review branch of this job, whatever its verdict."""
    vtid = job_of(root, job_tid)
    ids = {vtid, _BASE_TID(vtid)} - {""}
    alts = "|".join(re.escape(x) for x in sorted(ids, key=len, reverse=True))
    mine = re.compile(rf"lane/((rv2?)-(?:{alts})(?:-(?:cont|retry\d*|rq|r\d+|t\d+|nodiff))*)-swarm")
    dropped, out = ready.dropped_branches(root), []
    view = proof.pass_view()
    if view is not None and (refs := view.repo_refs(str(repo))) is not None:
        lines = [f"{r.removeprefix('refs/heads/')} {sha}" for r, (sha, _typ) in refs.items() if r.startswith("refs/heads/lane/rv")]
    else:
        lines = _git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/lane/rv*").splitlines()
    for line in lines:
        br, sha = line.split()
        if not (m := mine.fullmatch(br)) or br in dropped: continue
        out.append((br, sha, m.group(1), m.group(2)))
    return out

def _review_branches(repo, root, job_tid):
    """(branch, sha) of each review branch of this job whose verdict is land."""
    vtid = job_of(root, job_tid)
    out = []
    for br, sha, stem, p in _review_refs(repo, root, job_tid):
        own = [f.name for f in (root / "out").glob(f"{stem}.*.log")]   # this attempt's logs first
        v = ready.verdict(p, vtid, root=root, names=own or None)
        if own and stem != f"{p}-{vtid}" and "land" not in v.split(","):   # a continuation inherits the base review's verdict
            v = ready.verdict(p, vtid, root=root)
        if "land" in v.split(","): out.append((br, sha))
    return out

def _review_commit_files(repo, c, own):
    return [f for f in _git(repo, "diff", "--no-renames", "--name-only", f"{c}~1", c).splitlines() if not REPORT_FILE.search(f) or f in own]

def _take_review_commits(repo, wt, reviews, candidate, main, branch, all_reviews=()):
    """Apply the reviewers' code commits on top of the train branch, report files left out; "" or why one failed.
    all_reviews: every review branch of the job; one with code commits not in reviews is refused, never silently dropped."""
    if not (reviews or all_reviews): return ""
    own = set(_git(repo, "diff", "--no-renames", "--name-only", _FORK(repo, candidate, main), candidate).splitlines())
    dirs = {os.path.dirname(f) for f in own}
    old = [f"^{s}" for s in dict.fromkeys(_git(repo, "log", "-g", "--format=%H", f"refs/heads/{branch}").split())]   # every tip the branch had: after a rewrite the old build commits are not review fixes
    taken = {br for br, _ in reviews}
    for br, tip, *_ in all_reviews:
        if br in taken: continue
        for c in _git(repo, "log", "--reverse", "--no-merges", "--cherry-pick", "--right-only", "--format=%h",
                      f"{candidate}...{tip}", f"^{main}", f"^{ready.base_of(repo)}", *old).split():
            files = _review_commit_files(repo, c, own)
            if not files: continue
            clines = proof.cherry_lines(repo, main, c, f"{c}~1")
            if clines and clines[0].startswith("-"): continue
            return f"review branch {br} at {tip[:9]} has code commits not taken: {c}"
    for br, tip in reviews:
        if not old and _run(repo, "merge-base", "--is-ancestor", candidate, br)[0]:   # rewritten and no record of the old tips
            return f"{branch} was rewritten since {br} and has no reflog: not cherry-picking"
        for c in _git(repo, "log", "--reverse", "--merges", "--right-only", "--format=%h",
                      f"{candidate}...{tip}", f"^{main}", f"^{ready.base_of(repo)}", *old).split():
            files = _review_commit_files(repo, c, own)
            if files: return f"review branch {br} at {tip[:9]} has merge commit {c} with code not taken"
        for c in _git(repo, "log", "--reverse", "--no-merges", "--cherry-pick", "--right-only", "--format=%h",   # --cherry-pick skips patches the candidate already has
                      f"{candidate}...{tip}", f"^{main}", f"^{ready.base_of(repo)}", *old).split():
            files = _review_commit_files(repo, c, own)
            clines = proof.cherry_lines(repo, main, c, f"{c}~1")
            if not files or (clines and clines[0].startswith("-")): continue
            outside = [f for f in files if f not in own and not (
                pathlib.Path(f).match("test_*.py") and (os.path.dirname(f) in dirs or pathlib.Path(f).parent.name == "tests")
                and _run(repo, "cat-file", "-e", f"{candidate}:{f}")[0])]
            if outside:
                return f"review fix {c} from {br} touches files the build did not: {', '.join(outside)[:120]}"
            patch = subprocess.run(["git", "-C", str(repo), "diff", "--no-renames", "--binary", "--full-index", f"{c}~1", c, "--", *files], capture_output=True).stdout
            if subprocess.run(["git", "-C", str(wt), "apply", "--index", "--3way"], input=patch, capture_output=True).returncode:
                _run(wt, "reset", "-q", "--hard", "HEAD"); return f"review fix {c} from {br} does not apply"
            if _run(wt, "diff", "--cached", "--quiet")[0]:
                r = subprocess.run(["git", "-C", str(wt), "commit", "-q", "--reset-author", "-C", c], capture_output=True, text=True, env=_settings.commit_env(_settings.get("git.commit_name"), _settings.get("git.commit_email")))
                if r.returncode:
                    _run(wt, "reset", "-q", "--hard", "HEAD"); return f"review fix {c} from {br} could not commit: {(r.stderr or r.stdout).strip()[-60:]}"
    return ""
