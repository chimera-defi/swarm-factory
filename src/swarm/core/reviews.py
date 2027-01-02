"""Which reviews run: one review per change, and the checks that enforce it.

The runner asks here whether a finished branch already has its review (or verdict), whether a fixed branch is
due a re-review, and why a review brief must not start; the runner reaches it through configure()."""
from __future__ import annotations

import functools, hashlib, json, os, pathlib, re, subprocess, time

from swarm.core import brief as _brief, derived as _derived
from swarm.core import history as _history, config as _config, settings
from swarm.core.landing import state as _landing_state
from swarm.core.paths import fit_id, id_name, json_save, review_starts, review_stem_matches
from swarm.core.privacy import host_literals

_run = None   # the runner module, set by configure: this module may not import it
HEADER_KEYS = _brief.KEYS   # one header-key list (routing.HEADER_KEYS); the runner re-exports it
REVIEW_ID = re.compile(r"^rv\d*-")


def configure(run_module=None):
    """Wire the runner module; called once by the runner at import."""
    global _run
    if run_module is not None: _run = run_module


def brief_key(cwd, body, root=None):
    return hashlib.sha1(f"{root or repo_root(cwd)}\n{body}".encode()).hexdigest()[:16]


NOT_THE_WORK = {"cwd", "lane", "by", "pri", "priority", "speed", "campaign", "campaign_from"}   # who asked, where it stands in the queue, which lane

def job_key(headers, body):
    """Two briefs with one key ask for the same work: same repo, same text and the same headers that say what is run."""
    more = sorted((k, str(v).strip()) for k, v in headers.items() if k not in NOT_THE_WORK)
    return brief_key(headers.get("cwd", ""), f"{more}\n{body}")


BRANCH_ROW = re.compile(r"(?im)^\s*-\s+(\S+)\s+([0-9a-f]{7,40})(?:\s|$)")


def target_key(cwd, body, root=None):
    """Fingerprint of the branch+tip target set in a residue/rnl ruling brief, ignoring its changing id, instructions and row order."""
    if not re.search(r"(?im)^branches\b", body or ""): return ""
    rows = {(m[1], m[2].lower()[:7]) for m in BRANCH_ROW.finditer(body or "")}
    if not rows: return ""
    target = "\n".join(f"{branch} {sha}" for branch, sha in sorted(rows))
    return "t" + hashlib.sha1(f"{root or repo_root(cwd)}\nbranch-target\n{target}".encode()).hexdigest()[:15]


def nochange_keys(cwd, body, root=None):
    root = root or repo_root(cwd)
    keys = [brief_key(cwd, body, root)]
    if target := target_key(cwd, body, root): keys.append(target)
    return keys


def nochange_seen():
    try: return json.loads((_run.ROOT / "preflight.json").read_text())
    except (OSError, ValueError): return {}


def remember_nochange(task):
    """The same brief on the same repo HEAD would end no-change again (rv briefs name their commits, so they are left out)."""
    head = task.get("start") or _run.git(task["cwd"], "rev-parse", "HEAD")   # the commit the job ran on, not where main is now
    if not head or task["id"].startswith(("rv", "split-")): return
    with _run.pools.lock:
        seen = nochange_seen()
        for key in nochange_keys(task["cwd"], task["brief"]): seen[key] = head
        json_save(_run.ROOT / "preflight.json", seen, indent=None, sort_keys=False)


def rv_target(tid):
    """The job/branch an rv or rv2 review covers (`rv-x-nodiff` reviews x's no-diff retry)."""
    m = re.match(r"rv\d*-(.+)$", tid or "")
    return _run.base(m[1].removesuffix("-nodiff")) if m else ""


def review_target_present(tid, cwd, body="", opts=None):
    """True when this review's commit, branch or range endpoints resolve in cwd's repo (or the opts repo): its missing-target verdict can be re-asked for here."""
    opts = opts or {}
    repos = [x for x in dict.fromkeys((str(opts.get("repo") or ""), str(cwd or ""), repo_root(str(cwd or "")))) if x and os.path.isdir(x)]
    def has(rev):
        return any(_run.git(r, "rev-parse", "-q", "--verify", str(rev) + "^{commit}") for r in repos)
    if opts.get("commit"): return has(opts["commit"])
    if re.match(r"rv\d*-", tid or ""):
        target = rv_target(tid)
        if target and (has(f"lane/{target}-swarm") or has(target)): return True
    revs = _run.sandbox.review_revs(body or "")
    if revs: return all(has(r) for r in revs)
    return any(has(b) for b in _brief.named_branches(body or ""))


def reviewed_branch(tid, cwd):
    """The branch an rv brief in cwd reviews; infer lane/<id>-swarm, else a branch named <id>, when cwd is not on a lane branch."""
    br = _run.git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or ""
    if br.startswith("lane/") and not br.startswith(("lane/rv-", "lane/rv2-", "lane/train-", "lane/land-")):
        return br
    target, top = rv_target(tid), _run.git(cwd, "rev-parse", "--show-toplevel") or cwd
    ref = (_run.lp.lane_ref(top, f"lane/{target}-swarm") or _run.lp.lane_ref(top, target)) if target else ""   # an archived build keeps its full ref: git needs it; a branch made by hand has the target's own name
    return ref.removeprefix("refs/heads/") if ref else (br if br.startswith("lane/") else "")


def report_verdict(cwd, branch, tid):
    """True when a reports/*.md file naming this branch or job carries a VERDICT line and an rv log verdict exists."""
    names = dir_names(_run.OUT)
    if not any(_run.land_ready.verdict(p, tid, _run.ROOT, names) != "none" for p in ("rv", "rv2")): return False
    terms = {tid, branch, branch.removeprefix("lane/").removesuffix("-swarm")} - {""}
    if not terms: return False
    rx = {t: re.compile(rf"(?<!\w){re.escape(t)}(?!\w)") for t in terms}
    for root in dict.fromkeys(x for x in (repo_root(cwd), _run.git(cwd, "rev-parse", "--show-toplevel") or "") if x):
        rd = pathlib.Path(root) / "reports"
        try: files = sorted(rd.glob("**/*.md"))[:200] if rd.is_dir() else []
        except OSError: files = []
        for p in files:
            try: text = _run.ANSI.sub("", p.read_text(errors="replace")) if p.stat().st_size <= 1024 * 1024 else ""
            except OSError: continue
            if text and any(r.search(p.name) or r.search(text) for r in rx.values()) and _run.land_ready.RX.search(text): return True
    return False


def review_verdict_seen(tid, cwd=None, branch=None):
    """A land/drop verdict already exists in the review logs or in reports/."""
    names = dir_names(_run.OUT)
    logs = any(_run.land_ready.verdict(p, tid, _run.ROOT, names) != "none" for p in ("rv", "rv2"))
    return logs or bool(cwd and branch and report_verdict(cwd, branch, tid))


def dir_names(d):
    return _run.land_ready.listing(d)


@functools.lru_cache(maxsize=4)
def _batch_members(files):
    out = set()
    for f in files:
        try: out.update(re.findall(r"(?m)^## \d+\. (rv2?-\S+) \(", pathlib.Path(f).read_text(errors="replace")))
        except OSError: pass
    return out


def batched_reviews():
    """Reviews waiting or running inside a batch brief (rvb-*): their own file is in queue-merged/."""
    return _batch_members(tuple(sorted(str(p) for d in (_run.QUEUE, _run.TAKEN) for p in d.glob("rvb-*.md"))))


def _has_review(prefix, tid):
    """A brief of this one review (rv- or rv2-) is waiting, running or done."""
    stem = fit_id(f"{prefix}-", tid)
    if stem in batched_reviews() or f"{prefix}-{tid}" in batched_reviews(): return True
    pfx = prefix + "-"
    done_hit = False
    for d in (_run.QUEUE, _run.TAKEN, _run.DONE):   # done/ holds 12k briefs
        names = dir_names(d)
        for start in review_starts(tid, prefix):
            for name in _run.land_ready.starting(names, start):
                if name.endswith(".md") and review_stem_matches(name[:-3], tid, pfx):
                    if d is not _run.DONE: return True
                    done_hit = True
    if done_hit and _run.land_ready.verdict(prefix, tid, _run.ROOT) != "none": return True
    return False


def review_exists(tid, cwd=None, branch=None):
    """This branch/bundle already has its review brief (or its verdict); a clean rebase onto a same-patch twin is not reviewed again."""
    return any(_has_review(p, tid) for p in ("rv", "rv2")) or review_verdict_seen(tid, cwd, branch) or review_patch_seen(tid, cwd, branch)


_review_lane = {}   # review id -> the lane that took it


def same_model(tid, lane, age=0):
    """With review.other_model: this lane's model built the branch or gave the other review. After 6 hours any lane may take it, so one dead lane cannot hold a review for ever."""
    if not REVIEW_ID.match(tid or "") or age > 21600 or not _run.land_ready.config.review_rule()[1]: return False
    lanes, target = _run.pools.R["lanes"], rv_target(tid)
    model = lambda k: lanes.get(k, {}).get("model") or k
    used = {model(r.lane) for r in _ok_rows() if _run.base(r.job_id) == target}
    used |= {model(k) for i, k in _review_lane.items() if rv_target(i) == target and _run.base(i) != _run.base(tid)}
    used |= {model(r.lane) for r in _ok_rows() if r.job_id.startswith("rv") and rv_target(r.job_id) == target and _run.base(r.job_id) != _run.base(tid)}
    return model(lane) in used and any(_run.pools.cap.get(k, 0) and model(k) not in used for k in lanes)


def _ok_rows():
    """The ok rows of the status ledger (the reader itself lives in core.history)."""
    path = _history.status_file(_run.ROOT)
    try: st = os.stat(path)
    except OSError: return ()
    return _ok_rows_at(path, st.st_mtime_ns, st.st_size)


@functools.lru_cache(maxsize=2)
def _ok_rows_at(path, mtime_ns, size):
    """Parsed once per state of the ledger: an append or a rewrite changes its mtime or size."""
    return tuple(r for r in _history.rows(path) if r.status == "ok")


def ok_job_ids():
    return {r.job_id for r in _ok_rows()}


def job_succeeded(tid, ok_ids=None):
    """STATUS has an ok row for this exact branch-building job (failed/stopped WIP is not reviewable as finished work)."""
    return tid in (ok_job_ids() if ok_ids is None else ok_ids)


def patch_id(repo, main, ref):
    """Stable patch-id of the change main...ref, the same before and after a clean rebase; None when it cannot be read."""
    d = subprocess.run(["git", "-C", str(repo), "diff", f"{main}...{ref}"], capture_output=True)
    if d.returncode or not d.stdout: return None
    out = subprocess.run(["git", "patch-id", "--verbatim"], input=d.stdout, capture_output=True).stdout.split()
    return out[0] if out else None


def train_tested(branch, repo, st=None):
    """merge_train tested this branch's (or its resolve candidate's) present change; main moving or a clean rebase since then does not undo that."""
    if st is None: st = _run.land_ready.train_branches(_run.ROOT).get(branch, {})   # the train state is large: a caller holding the entry passes it
    if not isinstance(st, dict) or st.get("state") != "tested": return False
    ref = st.get("candidate") or branch
    sha, main, src = _run.git(repo, "rev-parse", ref), _run.default_branch(repo), st.get("src")
    return bool(sha and main and src) and (src == sha or (patch_id(repo, main, sha) or "") == patch_id(repo, main, src))


_DOC_DIR = re.compile(r"(?i)(?:^|/)(?:docs?|documentation|man|guides?)(?:/|$)")
_PROTECTED_DOC = re.compile(
    r"(?i)(?:^|/)(?:agents|claude|frames|routing|config)(?:\.[^/]*)?(?:/|$)"
    r"|(?:^|/)(?:rules|prompts?|skills|\.claude|\.opencode)(?:\.[^/]*)?(?:/|$)")


def _git_read(repo, *args):
    """Honours the injectable _run hook and --no-optional-locks; not the plain landing.state.run_git."""
    if _run is not None: return _run.git(str(repo), *args) or ""
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(repo), *args], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError): return ""


@functools.lru_cache(maxsize=8)
def _sensitive(patterns):
    return re.compile("|".join(f"(?:{p})" for p in patterns)) if patterns else None


def sensitive_diff(repo, base, ref):
    """True when base...ref adds a host address, or changes a path or line that matches review.sensitive."""
    if not repo or not base or not ref: return False
    names = _git_read(repo, "diff", "--no-renames", "--name-only", f"{base}...{ref}").splitlines()
    marked = _sensitive(tuple(settings.get("review.sensitive")))
    if marked and any(map(marked.search, names)): return True
    diff = _git_read(repo, "diff", "--no-renames", "-U0", f"{base}...{ref}")
    if any(host_literals(ln[1:]) for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")): return True
    return bool(marked) and any(marked.search(ln[1:]) for ln in diff.splitlines() if ln[:1] in "+-" and not ln.startswith(("+++", "---")))


def _prose(f):
    """A prose doc: any .md, or a .txt under a documentation directory; a root .txt is usually build/dependency config (requirements.txt, CMakeLists.txt)."""
    lf = f.lower()
    return lf.endswith(".md") or (lf.endswith(".txt") and bool(_DOC_DIR.search(f)))


_CODE_SMELL = re.compile(r"(?m)^\s{0,6}(?:import\s+\w|from\s+[\w.]+\s+import|def\s+\w+\s*\(|class\s+\w|function\s*\w*\s*\(|=>|->|lambda\s|SELECT\s|INSERT\s|<\?php|#!)")


def docs_only_diff(repo, base, ref):
    """True when base...ref changes only prose .md or docs-directory .txt files and no agent instruction, rule, prompt or config file."""
    files = [f for f in _git_read(repo, "diff", "--no-renames", "--name-only", f"{base}...{ref}").splitlines() if f]
    if not files or not all(_prose(f) and not _PROTECTED_DOC.search(f) for f in files): return False
    added = "\n".join(ln[1:] for ln in _git_read(repo, "diff", "--no-renames", "-U0", f"{base}...{ref}").splitlines()
                      if ln.startswith("+") and not ln.startswith("+++"))
    return not _CODE_SMELL.search(added)


def changed_lines(repo, base, ref):
    """Added plus deleted lines in base...ref, or None for a binary/odd diff."""
    ns, total = _git_read(repo, "diff", "--no-renames", "--numstat", f"{base}...{ref}"), 0
    for line in ns.splitlines():
        c = line.split("\t")
        if len(c) < 3 or c[0] == "-" or c[1] == "-": return None
        try: total += int(c[0]) + int(c[1])
        except ValueError: return None
    return total


def _shrink_arm(tid):
    """True when low-risk review shrinking applies to tid: switched on, and tid is not in the share that keeps the full review."""
    if not tid: return False
    from swarm.core import config, prompt
    return config.review_shrink() and not prompt.trial_arm(tid, "review", settings.get("review.holdout"))


def docs_review_skip(repo, base, ref, tid):
    """True when base...ref is prose docs only, never sensitive, and the 974 arm skips its review."""
    return (_shrink_arm(tid) and docs_only_diff(repo, base, ref) and not sensitive_diff(repo, base, ref)
            and (changed_lines(repo, base, ref) or 0) > 0)


def tiny_review(repo, base, ref, tid):
    """True when base...ref is a tiny non-sensitive code diff and shrinking applies to tid: one review, fast speed, never a second."""
    if not _shrink_arm(tid) or sensitive_diff(repo, base, ref) or docs_only_diff(repo, base, ref): return False
    n = changed_lines(repo, base, ref)
    return n is not None and 0 < n <= settings.get("review.tiny_lines")


def repo_unowned(repo):
    """True when the repo at repo (or owning repo of a worktree path) is in repos.unowned."""
    return os.path.basename(os.path.realpath(repo_root(str(repo)))).removesuffix(".git") in _run.land_ready.config.unowned()


def queue_review(tid, path, branch, base_tip, by="", repo=""):
    """Queue the review brief of a finished branch (two with review.count 2), atomically and only once."""
    if repo_unowned(repo or path): return False
    tip = (_run.git(repo or path, "rev-parse", branch) if branch else "") or _run.git(path, "rev-parse", "HEAD")
    if review_exists(tid, path, branch): return False
    tiny = tiny_review(repo or path, base_tip, tip or branch, tid)
    prefixes = (("rv", "Independent"), ("rv2", "Second independent"))
    todo = list(prefixes[:(1 if tiny else 2) if _run.land_ready.config.review_rule()[0] else 1])
    if not todo: return False
    owner = repo_root(repo or path)
    cwd = path if os.path.isdir(path) else owner or path   # never queue a review whose cwd is already gone
    at = f"repo: {owner}\ncommit: {tip}\n" if tip else ""   # take() reviews this commit if the worktree is gone by then
    for prefix, first in todo:
        rid = fit_id(f"{prefix}-", tid)
        p = _run.QUEUE / f"{rid}.md"
        tmp = p.with_name("." + p.name + ".tmp")
        fast = "speed: fast\n" if tiny and prefix == "rv" else ""
        lead = f"{first} review of commits {base_tip[:10]}..HEAD in this repo. "
        text = (f"cwd: {cwd}\nlane: any\npri: 7\n{fast}{by}{at}{lead}"
                + _run.sr.requirements_flag(repo or path, base_tip, tip or branch) + _run.sr.RV_ASK)
        tmp.write_text(_derived.mark_derived(_run.ROOT, rid, text, _run.pools.R))
        os.replace(tmp, p)
    return True


def queue_branch_review(tid, path, branch, repo, by=""):
    """Queue rv-<tid> when branch is ahead of the repo base and still has a substantive diff."""
    if repo_unowned(repo or path): return False
    base_ref = _run.land_ready.base_of(repo)
    ahead = _run.git(repo, "rev-list", "--count", f"{base_ref}..{branch}")
    tip = _run.git(repo, "rev-parse", base_ref) if ahead and ahead != "0" else ""
    if not tip: return False
    merge_base = _run.git(repo, "merge-base", base_ref, branch) or tip
    here = pathlib.Path(path).is_dir()
    if not _run.reviewable_diff(str(path if here else repo), merge_base, "HEAD" if here else branch, tid): return False
    return queue_review(tid, path, branch, merge_base, by, repo)


_REBASE_SUFFIX = re.compile(r"(?:-rebased|-rb|-rs|-r\d+)+$")


def review_patch_seen(tid, cwd=None, branch=None):
    """True when this branch's stable patch-id already has a LAND verdict on a branch or recorded review tip; a DROP never carries."""
    if not cwd or not branch: return False
    if not (repo := repo_root(cwd)) or not os.path.isdir(repo): return False
    base = _run.land_ready.base_of(repo)
    if not (pid := patch_id(repo, base, branch)): return False
    names, base_tid = dir_names(_run.OUT), _REBASE_SUFFIX.sub("", tid or "")
    def landed(ot):
        return "land" in (s := {v for p in ("rv", "rv2") for v in _run.land_ready.verdict(p, ot, _run.ROOT, names).split(",")}) and "drop" not in s
    for b in (_run.git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/lane/*-swarm") or "").splitlines():
        ot = b.removeprefix("lane/").removesuffix("-swarm")
        if b != branch and (ot == tid or ot == base_tid or _REBASE_SUFFIX.sub("", ot) == base_tid) and landed(ot) and patch_id(repo, base, b) == pid: return True
    for ot in dict.fromkeys((tid, base_tid)):
        if not landed(ot): continue
        for d, n in ((d, n) for d in (_run.ROOT / "done", _run.ROOT / "queue-merged") for n in dir_names(d)):
            if not n.endswith(".md") or not (review_stem_matches(n[:-3], ot, "rv-") or review_stem_matches(n[:-3], ot, "rv2-")): continue
            try: m = re.search(r"^commit: ([0-9a-f]{40})\b", (d / n).read_text(errors="replace")[:4000], re.M)
            except OSError: continue
            if m and patch_id(repo, base, m[1]) == pid: return True
    return False


def brief_review(tid, root=None, extra=()):
    """The `review:` header value (none/owner) for tid, its logical base or an explicit continuation extra, else ""."""
    return _brief.brief_review(root or _run.ROOT, tid, extra)


_reviewed_recent = {}


def reviewed_branch_recent(tid, cwd, ttl=60):
    """reviewed_branch, asked of git at most once a minute per brief: every lane thread looks at every queued review. skip_reason asks afresh before a start."""
    at, br = _reviewed_recent.get((tid, cwd), (0, ""))
    if time.time() - at > ttl:
        if len(_reviewed_recent) > 2000: _reviewed_recent.clear()
        br = reviewed_branch(tid, cwd); _reviewed_recent[tid, cwd] = (time.time(), br)
    return br


_QTR = {}   # merge-train state stat -> the scan already answered for that version: its tested rows did not change since


def queue_tested_reviews():
    """The backstop to receipt(): one rv for a finished branch the merge train tested that has none (a resolver's output, an older branch).
    The tested rows only change with the merge-train state file, so an unchanged file is not scanned again every 15 s."""
    path = _landing_state.train_path(_run.ROOT)
    try: st = path.stat(); key = (str(path), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    except OSError: key = (str(path), None)
    if _QTR.get(key[0]) == key: return 0
    n, ok_ids = 0, ok_job_ids()
    for branch, row in _run.land_ready.train_branches(_run.ROOT).items():
        if not isinstance(row, dict) or row.get("state") != "tested" or not row.get("repo") or not row.get("tid"): continue
        repo, tid = str(row["repo"]), str(row["tid"])
        if repo_unowned(repo): continue
        ref, rtid = str(row.get("candidate") or branch), str(row.get("review_tid") or tid)
        if brief_review(tid, extra=(rtid,) if _run.base(rtid) == tid else ()) in ("none", "owner"): continue
        wt = _run.WORK / rtid
        if not job_succeeded(rtid, ok_ids) or review_exists(tid, wt, ref) or not train_tested(branch, repo, row): continue
        rtid = tid
        by = next((f"by: run:{_run.sr.brief_owner(tid, (d / f'{tid}.md').read_text(errors='replace'))}\n"
                   for d in (_run.DONE, _run.QUEUE, _run.TAKEN, _run.ROOT / "queue-parked", _run.ROOT / "queue-merged") if (d / f"{tid}.md").exists()), "")
        n += int(queue_branch_review(rtid, wt, ref, repo, by))
    _QTR[key[0]] = key
    return n


@functools.lru_cache(maxsize=512)
def repo_root(cwd):
    """Canonical owning repo directory, including when cwd sits in a linked worktree."""
    def git(*a):
        if _run is not None: return _run.git(str(cwd), *a)
        from swarm.core.landing import state as landing_state
        r = landing_state.git_proc(cwd, "--no-optional-locks", *a, timeout=30, stdin=subprocess.DEVNULL, unavailable=subprocess.CompletedProcess(a, 124, "", "git unavailable"))
        return r.stdout.strip() if r.returncode == 0 else None
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and pathlib.Path(common).name == ".git": return os.path.realpath(str(pathlib.Path(common).parent))
    return os.path.realpath(git("rev-parse", "--show-toplevel") or str(cwd))


def landed_names():
    """Branch names recorded in the landed ledger, without the lane/ prefix (core.landing owns the file)."""
    return {w.removeprefix("lane/") for w in _run.lp.landed_set(_run.ROOT)}


def worked_bases():
    """Base ids with committed work recorded earlier (an ok STATUS row with commits>=1); a patch in out/ is no record."""
    return _worked_in(_ok_rows())


_worked = (None, frozenset())
def _worked_in(rows):
    """Asked for every queued brief under the start lock, so worked out once per parsed ledger (the same tuple until it changes)."""
    global _worked
    got = _worked
    if got[0] is not rows: got = _worked = (rows, frozenset(_run.base_all(r.job_id) for r in rows if re.search(r"commits=[1-9]\d*", r.detail or "")))
    return got[1]


def branch_landed(tid, repo, main=None):
    """True when this brief's branch already carries its work on main (merged and work recorded); an empty no-work branch still runs."""
    main, names, recorded = main or _run.rebase.default_branch(repo), landed_names(), _run.base_all(tid) in worked_bases()
    for br in (f"lane/{tid}-swarm", f"lane/{_run.base(tid)}-swarm"):
        ref = _run.lp.lane_ref(repo, br); exists = bool(ref)
        merged = exists and _run.git(repo, "rev-list", "--count", f"{main}..{ref}") == "0"
        worked = recorded or merged and br == f"lane/{tid}-swarm" and _run.lp.landed_proof(repo, br, main, status_file=_history.status_file(_run.ROOT))[0]
        if exists and merged and worked: return True
        if br.removeprefix("lane/") in names and not (exists and merged and not worked): return True
    return False


def record_reviewed(task):
    """Write down the commit a review starts on (its header's, else what its brief or the review it continues names, else the branch tip), so landing need not guess from prose."""
    tid, cwd = task["id"], task["cwd"]
    if not REVIEW_ID.match(tid or ""): return
    lr, up = _run.land_ready, re.sub(r"-(cont|retry|nodiff)$", "", tid)
    said = (task.get("opts") or {}).get("commit") or _brief.review_sha(task.get("brief", "")) or (lr._reads(_run.ROOT, up) if up != tid else "")
    ref = said or reviewed_branch(tid, cwd)
    if not ref or not (sha := _run.git(cwd, "rev-parse", "-q", "--verify", ref + "^{commit}")): return
    p = lr.recorded_file(_run.ROOT, tid)
    try: p.parent.mkdir(exist_ok=True); p.write_text(sha + "\n")
    except OSError: pass


def lands_only_prose(cwd, tid, body):
    """True when the diff this review covers is documents and reports only; unreadable counts as code."""
    ref = _brief.review_sha(body) or reviewed_branch(tid, cwd)
    try: ref = _run.land_ready.recorded_file(_run.ROOT, tid).read_text().strip()
    except OSError: pass
    base = (m := re.search(r"commits (\w+)\.\.", body)) and m[1] or (ref and _run.git(cwd, "merge-base", _run.land_ready.base_of(cwd), ref))
    files = _git_read(cwd, "diff", "--no-renames", "--name-only", f"{base}...{ref}").splitlines() if base and ref else []
    return bool(files) and all(f.startswith("reports/") or (_prose(f) and not _PROTECTED_DOC.search(f)) for f in files if f)


def re_review_due(tid, cwd, body):
    """A re-review whose reviewed sha differs from the branch head: a fixed branch is re-reviewed under any rv/rv2 id."""
    if not tid.startswith("rv"): return False
    m = re.search(r"commits \w+\.\.([0-9a-f]{40}|HEAD)\b", body) if _run.round_of(tid).endswith("-rq") else None
    sha = _run.git(cwd, "rev-parse", "-q", "--verify", m[1] + "^{commit}") if m else ""
    if sha:
        got, changed = _run.land_ready.standing(cwd, _run.land_ready.base_of(cwd), sha, rv_target(tid), _run.ROOT, dir_names(_run.OUT))
        if changed and not got: return True
    own = _run.land_ready.config.review_rule()[0] and bool(REVIEW_ID.match(tid or ""))
    named, (seen, shas) = _brief.review_sha(body), _history.review_verdict_shas(_history.status_file(_run.ROOT), rv_target(tid), tid.split("-")[0] if own else "")
    if named and seen and shas: return not any(_brief.same_commit(named, x) for x in shas)
    branch, repo = reviewed_branch(tid, cwd), repo_root(cwd)
    head = _run.git(repo, "rev-parse", "-q", "--verify", branch + "^{commit}") if branch else ""
    if not head: return False
    hm, rm = re.search(r"(?m)^commit: ([0-9a-f]{40})\b", body), re.search(r"commits \w+\.\.([0-9a-f]{40}|HEAD)\b", body)
    end = ("HEAD" if rm[1] == "HEAD" else rm[1] + "^{commit}") if rm else ""
    reviewed = hm[1] if hm else (_run.git(cwd, "rev-parse", "-q", "--verify", end) or "" if end else "")
    if not reviewed:
        reviewed = next((s for tok in re.findall(r"\b[0-9a-f]{40}\b", body) if (s := _run.git(cwd, "rev-parse", "-q", "--verify", tok + "^{commit}"))), "")
    got, changed0 = _run.land_ready.standing(repo, _run.land_ready.base_of(repo), head, rv_target(tid), _run.ROOT, dir_names(_run.OUT))
    if not own:
        _vseen2, _vshas2 = _history.review_verdict_shas(_history.status_file(_run.ROOT), rv_target(tid), "")
        _rev2 = (hm[1] if hm else "") or named
        if _rev2 and _vshas2 and not any(_brief.same_commit(_rev2, x) for x in _vshas2): return True
        if got: return False
        changed = changed0
    else:
        names = dir_names(_run.OUT); base = _run.land_ready.base_of(repo)
        same, other = _run.land_ready.reviewed_as_is(repo, base, head, rv_target(tid), _run.ROOT)
        only = same if other else None
        covered = [p for p in ("rv", "rv2") if [x for x in _run.land_ready.verdict(p, rv_target(tid), _run.ROOT, names, only).split(",") if x != "none"]]
        if tid.split("-")[0] in covered:
            _vseen, _vshas = _history.review_verdict_shas(_history.status_file(_run.ROOT), rv_target(tid), tid.split("-")[0])
            _rev = (hm[1] if hm else "") or named
            if _rev and _vshas and not any(_brief.same_commit(_rev, x) for x in _vshas): return True
            return False
        changed = bool(other)
    return bool(reviewed and reviewed != head) or changed


_NAMED_CONFLICT = re.compile(r"\bconflicts? of lane/(\S+)-swarm\b")


def resolver_target(tid, repo, body=""):
    """Target build id of a res-/resb-/rb-/rbb- brief: the one branch its text names, else its id without an optional repo-name prefix (rb-/rbb-). A sweep's id returns every day, so the id alone may mean an older branch."""
    if not tid.startswith("rbb-") and (named := _NAMED_CONFLICT.search(body or "")): return named[1]
    target = _run.requeue_target(tid)
    if not target:
        return ""
    prefix = f"{id_name(pathlib.Path(repo).name)}-" if repo else ""
    if tid.startswith(("rb-", "rbb-")) and prefix and target.startswith(prefix):
        alt = target.removeprefix(prefix)
        if alt and not _run.lp.lane_ref(repo, f"lane/{target}-swarm"):
            return alt
    return target


_REVIEW_STEM = re.compile(r"^(rv|rv2|hamster-rv)")
_RETRY_ROUND = re.compile(r"-(?:retry|rq)(?:-|$)")
_END_STATUS = re.compile(r"^(ok|reviewed|fail|dropped|stuck|skipped|cancelled|noop|no_work|timeout|stopped|requeued|bad brief)")


@functools.lru_cache(maxsize=2)
def _ended_at(path, mtime_ns, size):
    """job id -> its latest ledger status; a job whose last row is an end status is no longer running."""
    out = {}
    try: rows = _history.rows(path)
    except Exception: return out
    for r in rows:
        if r.job_id: out[r.job_id] = r.status or ""
    return out


def ended_ids(path=None):
    """job ids whose latest STATUS row is an end (ok/reviewed/fail/stopped/...): not running."""
    path = path if path is not None else _history.status_file(_run.ROOT)
    try: st = os.stat(path)
    except OSError: return {}
    return {job for job, st_ in _ended_at(path, st.st_mtime_ns, st.st_size).items() if _END_STATUS.match(st_)}


_FAILISH = re.compile(r"^fail|sandbox error|commit failed|no-run")


def last_statuses(path=None):
    """job id -> its latest STATUS row's status."""
    path = path if path is not None else _history.status_file(_run.ROOT)
    try: st = os.stat(path)
    except OSError: return {}
    return _ended_at(path, st.st_mtime_ns, st.st_size)


def _cli_target(tid):
    """rv_target without the runner: the reviewed job id of a review id, rounds stripped."""
    m = re.match(r"rv\d*-(.+)$", tid or "")
    if not m: return ""
    return re.sub(r"(-cont|-retry|-rq)+$", "", m[1].removesuffix("-nodiff"))


def running_review_siblings(tid, cwd="", root=None):
    """Review briefs already running (taken/, no end row yet) that review the same branch as tid's review would.

    The original review of the branch, its rv2 twin and any sibling retry all count: one review per change, never paired."""
    if not tid.startswith(("rv", "rv2", "hamster-rv")): return []
    root = pathlib.Path(root) if root else (_run.ROOT if _run is not None else None)
    if root is None: return []
    target, branch, out = rv_target(tid) if _run is not None else _cli_target(tid), "", []
    if _run is not None and tid.startswith(("rv", "rv2")): branch = reviewed_branch(tid, cwd) or ""
    ended = ended_ids(_history.status_file(root))
    try: taken = sorted((root / "taken").glob("*.md")) if (root / "taken").is_dir() else []
    except OSError: taken = []
    for p in taken:
        stem = p.stem
        if stem == tid or not _REVIEW_STEM.match(stem): continue
        try: _text, headers, _b = _brief._read_brief_entry(p)
        except Exception: continue
        tgt = rv_target(stem) if _run is not None else _cli_target(stem)
        if target and tgt == target: out.append(stem); continue
        if _run is None: continue
        sb = reviewed_branch(stem, headers.get("cwd") or "") or ""
        if branch and sb and sb == branch: out.append(stem)
    base = _run.base(tid) if _run is not None else re.sub(r"(-cont|-retry|-rq)+$", "", tid or "")
    last = last_statuses(_history.status_file(root)) if _run is not None else {}
    out = [s for s in dict.fromkeys(out) if not (s == base and _FAILISH.search(last.get(s, "")))]   # the job itself failed on the box: its retry may still go
    return [s for s in out if s not in ended]


_SKIP = {}
def _superseded_review(tid, target, branch):
    """Match the actual branch. A retry or handoff to this review still needs it."""
    if not tid.startswith("rv-") or not target or branch != f"lane/{target}-swarm":
        return False
    rows = _run.land_ready.landing_state.tsv_rows(pathlib.Path(_run.ROOT) / "dropped.tsv")
    for row in reversed(rows):
        if row[0] not in (branch, target): continue
        if len(row) < 2 or not row[1].startswith(("superseded-by:", "carried-by:")): return False
        successor = _history.successor_id(row[1]).split("@")[0]
        if successor.startswith("lane/"):
            successor = successor[5:].removesuffix("-swarm").removesuffix("-train")
        return bool(successor) and _run.base(successor) not in (target, _run.base(tid))
    return False


def skip_reason(tid, cwd, body, fresh=True, commit=""):
    """Why this brief must not start (the work is done or queued elsewhere), else None. commit: what its header says it reviews. fresh asks now; not fresh reuses the scan answer for up to a minute while HEAD, main and the ledgers are unchanged."""
    if not fresh:
        key = _skip_key(tid, cwd, f"{commit}\n{body}")
        if key in _SKIP: return _SKIP[key]
        with _run.lp.ref_pass(): why = _skip_reason(tid, cwd, body, commit)
        if len(_SKIP) > 4000: _SKIP.clear()
        _SKIP[key] = why; return why
    with _run.lp.ref_pass(): return _skip_reason(tid, cwd, body, commit)
_SKIP_REFS = {}   # cwd -> (default ref, ref-file stats, revs): the key's git answer, re-asked only when a ref moved


def _git_link(path):
    """The git dir behind a checkout or linked worktree path, following a .git file; None when unreadable."""
    g = pathlib.Path(str(path)) / ".git"
    try:
        if g.is_file(): return pathlib.Path(os.path.abspath(str(g.parent / g.read_text(errors="replace").split(":", 1)[1].strip())))
    except (OSError, IndexError): return None
    return g if g.exists() else None


def _ref_stats(cwd, repo, ref):
    common = _git_link(repo) or (pathlib.Path(str(repo)) / ".git")
    wd = _git_link(cwd) or common
    paths = [common / "HEAD", wd / "HEAD", common / "packed-refs", common / "refs/remotes/origin/HEAD",
             common / "refs/heads/main", common / "refs/heads/master"]
    if ref:
        paths += ([common / ref] if ref.startswith("refs/")
                  else [common / "refs" / "heads" / ref, common / "refs" / "remotes" / ref])
    for p in (common / "HEAD", wd / "HEAD", common / "refs/remotes/origin/HEAD"):
        try:
            line = p.read_text(errors="replace").strip()
            if line.startswith("ref: "): paths.append(common / line[5:].strip())
        except OSError: pass
    out = []
    for p in dict.fromkeys(paths):
        try: s = p.stat(); out.append((str(p), s.st_mtime_ns, s.st_size, s.st_ino))
        except OSError: out.append((str(p), None))
    return tuple(out)


def _skip_refs(cwd):
    repo = repo_root(cwd)
    ent = _SKIP_REFS.get(cwd)
    if ent and ent[1] == _ref_stats(cwd, repo, ent[0]): return ent[2]
    ref = _run.rebase.default_branch(repo)
    got = _run.git(cwd, "rev-parse", "HEAD", ref)
    if len(_SKIP_REFS) > 2000: _SKIP_REFS.clear()
    _SKIP_REFS[cwd] = (ref, _ref_stats(cwd, repo, ref), got)
    return got


def _skip_key(tid, cwd, body):
    root = pathlib.Path(_run.ROOT); st = []
    for p in (root / "dropped.tsv", _history.status_file(root), root / "preflight.json"):
        try: s = p.stat(); st.append((s.st_mtime_ns, s.st_size))
        except OSError: st.append(None)
    minute = int(time.time() // 60)
    return (_config.tuning(_run.pools.R, "skip_superseded_reviews"), tid, cwd, hash(body), _skip_refs(cwd), minute, tuple(st))   # the minute bounds what no key shows: logs, reports, running reviews
def _skip_reason(tid, cwd, body, commit=""):
    if tid.startswith("rv") and repo_unowned(cwd): return "unowned repo"
    if tid.startswith("rv") and _run.rv_no_diff(cwd, body, reviewed_branch(tid, cwd) or "HEAD"):
        return "no diff against its base"
    repo = repo_root(cwd); main = _run.rebase.default_branch(repo)
    try:
        ok = _run.lp.landed_proof(repo, f"lane/{tid}-swarm", main, status_file=_history.status_file(_run.ROOT))[0]
    except Exception:
        ok = False
    if branch_landed(tid, repo, main) or ok:
        return "branch already landed or dropped"
    target = ""
    if tid.startswith(("res-", "resb-", "rb-", "rbb-", "req-")):
        target = resolver_target(tid, repo, body)
    elif re.search(r"(?:-again\d*|-cont|-retry|-rq)+$", tid):
        target = _run.requeue_target(tid)
    if target and target != tid:
        try:
            tok = _run.lp.landed_proof(repo, f"lane/{target}-swarm", main, status_file=_history.status_file(_run.ROOT))[0]
        except Exception:
            tok = False
        if branch_landed(target, repo, main) or tok:
            return "target already landed"
        if _run.dropped_target(tid, target, body): return "target dropped"
    if any((d / f"{tid}-{s}.md").exists() for d in (_run.QUEUE, _run.TAKEN, _run.DONE) for s in ("cont", "retry", "rq")):
        return "superseded by its -cont, -retry or -rq"
    if tid.startswith(("rv", "rv2")) and _RETRY_ROUND.search(tid):
        sibs = running_review_siblings(tid, cwd)
        if sibs:
            return f"review still running: {', '.join(sibs[:3])}"
    if tid.startswith("rv"):
        target, branch = rv_target(tid), reviewed_branch(tid, cwd)
        if _config.tuning(_run.pools.R, "skip_superseded_reviews") and _superseded_review(tid, target, branch):
            return "review target superseded"
        repo = repo_root(cwd)
        if branch and _run.git(repo, "rev-list", "--count", f"{_run.land_ready.base_of(repo)}..{branch}") == "0":
            return "reviewed branch has no commits ahead"
        own = _run.land_ready.config.review_rule()[0] and bool(REVIEW_ID.match(tid or ""))   # two reviews: each one's own verdict ends it, not the other's
        done = _run.land_ready.verdict(tid.split("-")[0], target, _run.ROOT, dir_names(_run.OUT)) != "none" if own else target and review_verdict_seen(target, cwd, branch)
        if target and done and not re_review_due(tid, cwd, f"commit: {commit}\n{body}" if commit else body):
            return "review verdict already exists"
    seen, head = nochange_seen(), _run.git(cwd, "rev-parse", "HEAD")
    if head and any(seen.get(key) == head for key in nochange_keys(cwd, body)):
        return "no-change on this base before"
    return None
