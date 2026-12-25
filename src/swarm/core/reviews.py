"""Which reviews run: one review per change, and the checks that enforce it.

The runner asks here whether a finished branch already has its review (or verdict), whether a fixed branch is
due a re-review, and why a review brief must not start; run.py reaches it through configure()."""
from __future__ import annotations

import functools, hashlib, json, os, pathlib, re, subprocess, time

from swarm.core import brief as _brief
from swarm.core import history as _history

_run = None   # the runner module, injected by run.py: this module may not import a flat module
HEADER_KEYS = _brief.KEYS   # one header-key list (routing.HEADER_KEYS); run.py re-exports it


def configure(run_module=None):
    """Wire the runner module; called once by run.py at import."""
    global _run
    if run_module is not None: _run = run_module


def brief_key(cwd, body):
    return hashlib.sha1(f"{repo_root(cwd)}\n{body}".encode()).hexdigest()[:16]


def nochange_seen():
    try: return json.loads((_run.ROOT / "preflight.json").read_text())
    except (OSError, ValueError): return {}


def remember_nochange(task):
    """The same brief on the same repo HEAD would end no-change again (rv briefs name their commits, so they are left out)."""
    head = task.get("start") or _run.git(task["cwd"], "rev-parse", "HEAD")   # the commit the job ran on, not where main is now
    if not head or task["id"].startswith(("rv", "split-")): return
    with _run.pools.lock:
        tmp = _run.ROOT / ".preflight.json.tmp"
        tmp.write_text(json.dumps({**nochange_seen(), brief_key(task["cwd"], task["brief"]): head})); os.replace(tmp, _run.ROOT / "preflight.json")


def rv_target(tid):
    """The job/branch an rv or rv2 review covers (`rv-x-nodiff` reviews x's no-diff retry)."""
    m = re.match(r"rv\d*-(.+)$", tid or "")
    return _run.base(m[1].removesuffix("-nodiff")) if m else ""


def reviewed_branch(tid, cwd):
    """The lane branch an rv brief in cwd reviews; infer lane/<id>-swarm when cwd is the repo checkout."""
    br = _run.git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or ""
    if br.startswith("lane/") and not br.startswith(("lane/rv-", "lane/rv2-", "lane/train-", "lane/land-")):
        return br
    target, top = rv_target(tid), _run.git(cwd, "rev-parse", "--show-toplevel") or cwd
    ref = _run.lp.lane_ref(top, f"lane/{target}-swarm") if target else ""   # an archived build keeps its full ref: git needs it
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
    stem = f"{prefix}-{tid}"
    if stem in batched_reviews(): return True
    cont = re.compile(re.escape(stem) + r"(?:-cont|-retry|-rq)+")
    return any(name.endswith(".md") and (name[:-3] == stem or cont.fullmatch(name[:-3]))
               for d in (_run.QUEUE, _run.TAKEN, _run.DONE) for name in _run.land_ready.starting(dir_names(d), stem))   # done/ holds 12k briefs


def review_exists(tid, cwd=None, branch=None):
    """This branch/bundle already has its review brief (or its verdict); a clean rebase onto a same-patch twin is not reviewed again."""
    return any(_has_review(p, tid) for p in ("rv", "rv2")) or review_verdict_seen(tid, cwd, branch) or review_patch_seen(tid, cwd, branch)


_review_lane = {}   # review id -> the lane that took it


def same_model(tid, lane, age=0):
    """With review.other_model: this lane's model built the branch or gave the other review. After 6 hours any lane may take it, so one dead lane cannot hold a review for ever."""
    if not tid.startswith(("rv-", "rv2-")) or age > 21600 or not _run.land_ready.config.review_rule()[1]: return False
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


def queue_review(tid, path, branch, base_tip, by="", repo=""):
    """Queue the review brief of a finished branch (two with review.count 2), atomically and only once."""
    if review_exists(tid, path, branch): return False
    tip = _run.git(path, "rev-parse", "HEAD") or _run.git(repo, "rev-parse", branch)
    owner = repo_root(repo or path)
    cwd = path if os.path.isdir(path) else owner or path   # never queue a review whose cwd is already gone
    at = f"repo: {owner}\ncommit: {tip}\n" if tip else ""   # take() reviews this commit if the worktree is gone by then
    for prefix, first in (("rv", "Independent"), ("rv2", "Second independent"))[:2 if _run.land_ready.config.review_rule()[0] else 1]:
        p = _run.QUEUE / f"{prefix}-{tid}.md"
        tmp = p.with_name("." + p.name + ".tmp")
        tmp.write_text(
            f"cwd: {cwd}\nlane: any\npri: 7\n{by}{at}{first} review of commits {base_tip[:10]}..HEAD in this repo. "
            + _run.sr.requirements_flag(repo or path, base_tip, tip or branch) + _run.sr.RV_ASK)
        os.replace(tmp, p)
    return True


def queue_branch_review(tid, path, branch, repo, by=""):
    """Queue rv-<tid> when branch is ahead of the repo base and still has a substantive diff."""
    base_ref = _run.land_ready.base_of(repo)
    ahead = _run.git(repo, "rev-list", "--count", f"{base_ref}..{branch}")
    tip = _run.git(repo, "rev-parse", base_ref) if ahead and ahead != "0" else ""
    if not tip: return False
    merge_base = _run.git(repo, "merge-base", base_ref, branch) or tip
    here = pathlib.Path(path).is_dir()
    if not _run.reviewable_diff(str(path if here else repo), merge_base, "HEAD" if here else branch): return False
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
        stem = re.compile(rf"rv2?-{re.escape(ot)}(?:-cont|-retry|-rq|-nodiff)*")
        for d, n in ((d, n) for d in (_run.ROOT / "done", _run.ROOT / "queue-merged") for n in dir_names(d)):
            if not n.endswith(".md") or not stem.fullmatch(n[:-3]): continue
            try: m = re.search(r"^commit: ([0-9a-f]{40})\b", (d / n).read_text(errors="replace")[:4000], re.M)
            except OSError: continue
            if m and patch_id(repo, base, m[1]) == pid: return True
    return False


def brief_review_none(tid, root=None, extra=()):
    """True when the brief for tid (or an explicit continuation extra) carries `review: none` (header parsing from core.brief)."""
    root = pathlib.Path(root or _run.ROOT)
    for bid in dict.fromkeys(x for x in (tid, _run.base(tid), *extra) if x):
        for d in ("done", "taken", "queue", "queue-merged", "queue-parked"):
            try: headers = _run._read_brief_cached(root / d / f"{bid}.md")[1]
            except OSError: continue
            if headers.get("review", "").strip().lower() == "none": return True
    return False


_reviewed_recent = {}


def reviewed_branch_recent(tid, cwd, ttl=60):
    """reviewed_branch, asked of git at most once a minute per brief: every lane thread looks at every queued review. skip_reason asks afresh before a start."""
    at, br = _reviewed_recent.get((tid, cwd), (0, ""))
    if time.time() - at > ttl:
        if len(_reviewed_recent) > 2000: _reviewed_recent.clear()
        br = reviewed_branch(tid, cwd); _reviewed_recent[tid, cwd] = (time.time(), br)
    return br


def queue_tested_reviews():
    """The backstop to receipt(): one rv for a finished branch the merge train tested that has none (a resolver's output, an older branch)."""
    n, ok_ids = 0, ok_job_ids()
    for branch, st in _run.land_ready.train_branches(_run.ROOT).items():
        if not isinstance(st, dict) or st.get("state") != "tested" or not st.get("repo") or not st.get("tid"): continue
        repo, tid = str(st["repo"]), str(st["tid"])
        ref, rtid = str(st.get("candidate") or branch), str(st.get("review_tid") or tid)
        if brief_review_none(tid, extra=(rtid,) if _run.base(rtid) == tid else ()): continue
        wt = _run.WORK / rtid
        if not job_succeeded(rtid, ok_ids) or review_exists(tid, wt, ref) or not train_tested(branch, repo, st): continue
        by = next((f"by: run:{_run.sr.brief_owner(tid, (d / f'{tid}.md').read_text(errors='replace'))}\n"
                   for d in (_run.DONE, _run.QUEUE, _run.TAKEN, _run.ROOT / "queue-parked", _run.ROOT / "queue-merged") if (d / f"{tid}.md").exists()), "")
        n += int(queue_branch_review(tid, wt, ref, repo, by))
    return n


@functools.lru_cache(maxsize=512)
def repo_root(cwd):
    """Canonical owning repo directory, including when cwd sits in a linked worktree."""
    def git(*a):
        if _run is not None: return _run.git(str(cwd), *a)
        try:
            r = subprocess.run(["git", "--no-optional-locks", "-C", str(cwd), *a], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            return r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError): return None
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and pathlib.Path(common).name == ".git": return os.path.realpath(str(pathlib.Path(common).parent))
    return os.path.realpath(git("rev-parse", "--show-toplevel") or str(cwd))


def landed_names():
    """Branch names recorded in the landed ledger, without the lane/ prefix (core.landing owns the file)."""
    return {w.removeprefix("lane/") for w in _run.lp.landed_set(_run.ROOT)}


def worked_bases():
    """Base ids with committed work recorded earlier (an ok STATUS row with commits>=1); a patch in out/ is no record."""
    return {_run.base_all(r.job_id) for r in _ok_rows() if re.search(r"commits=[1-9]\d*", r.detail or "")}


def branch_landed(tid, repo):
    """True when this brief's branch already carries its work on main (merged and work recorded); an empty no-work branch still runs."""
    main, names, recorded = _run.rebase.default_branch(repo), landed_names(), _run.base_all(tid) in worked_bases()
    for br in (f"lane/{tid}-swarm", f"lane/{_run.base(tid)}-swarm"):
        ref = _run.lp.lane_ref(repo, br); exists = bool(ref)
        merged = exists and _run.git(repo, "rev-list", "--count", f"{main}..{ref}") == "0"
        worked = recorded or merged and br == f"lane/{tid}-swarm" and _run.lp.landed_proof(repo, br, main, status_file=_history.status_file(_run.ROOT))[0]
        if exists and merged and worked: return True
        if br.removeprefix("lane/") in names and not (exists and merged and not worked): return True
    return False


def re_review_due(tid, cwd, body):
    """A re-review whose reviewed sha differs from the branch head: a fixed branch is re-reviewed under any rv/rv2 id."""
    if not tid.startswith("rv"): return False
    m = re.search(r"commits \w+\.\.([0-9a-f]{40}|HEAD)\b", body) if _run.round_of(tid).endswith("-rq") else None
    sha = _run.git(cwd, "rev-parse", "-q", "--verify", m[1] + "^{commit}") if m else ""
    if sha:
        got, changed = _run.land_ready.standing(cwd, _run.land_ready.base_of(cwd), sha, rv_target(tid), _run.ROOT, dir_names(_run.OUT))
        if changed and not got: return True
    branch, repo = reviewed_branch(tid, cwd), repo_root(cwd)
    head = _run.git(repo, "rev-parse", "-q", "--verify", branch + "^{commit}") if branch else ""
    if not head: return False
    hm, rm = re.search(r"(?m)^commit: ([0-9a-f]{40})\b", body), re.search(r"commits \w+\.\.([0-9a-f]{40}|HEAD)\b", body)
    end = ("HEAD" if rm[1] == "HEAD" else rm[1] + "^{commit}") if rm else ""
    reviewed = hm[1] if hm else (_run.git(cwd, "rev-parse", "-q", "--verify", end) or "" if end else "")
    if not reviewed:
        reviewed = next((s for tok in re.findall(r"\b[0-9a-f]{40}\b", body) if (s := _run.git(cwd, "rev-parse", "-q", "--verify", tok + "^{commit}"))), "")
    got, changed = _run.land_ready.standing(repo, _run.land_ready.base_of(repo), head, rv_target(tid), _run.ROOT, dir_names(_run.OUT))
    if got: return False   # a verdict already covers what the branch holds now
    return bool(reviewed and reviewed != head) or changed


def _resolver_target(tid, repo):
    """Target build id of a res-/resb-/rb-/rbb- brief, stripping an optional repo-name prefix on rb-/rbb-."""
    target = _run.requeue_target(tid)
    if not target:
        return ""
    prefix = f"{pathlib.Path(repo).name}-" if repo else ""
    if tid.startswith(("rb-", "rbb-")) and prefix and target.startswith(prefix):
        alt = target.removeprefix(prefix)
        if alt and not _run.lp.lane_ref(repo, f"lane/{target}-swarm"):
            return alt
    return target


def skip_reason(tid, cwd, body):
    """Why this brief must not start (the work is done or queued elsewhere), else None."""
    if tid.startswith("rv") and _run.rv_no_diff(cwd, body, reviewed_branch(tid, cwd) or "HEAD"):
        return "no diff against its base"
    repo = repo_root(cwd)
    try:
        ok = _run.lp.landed_proof(repo, f"lane/{tid}-swarm", _run.rebase.default_branch(repo), status_file=_history.status_file(_run.ROOT))[0]
    except Exception:
        ok = False
    if branch_landed(tid, repo) or ok:
        return "branch already landed or dropped"
    if tid.startswith(("res-", "resb-", "rb-", "rbb-")):
        target = _resolver_target(tid, repo)
        if target:
            try:
                tok = _run.lp.landed_proof(repo, f"lane/{target}-swarm", _run.rebase.default_branch(repo), status_file=_history.status_file(_run.ROOT))[0]
            except Exception:
                tok = False
            if branch_landed(target, repo) or tok:
                return "target already landed"
            if {target, f"lane/{target}-swarm"} & _run.land_ready.dropped_branches(_run.ROOT):
                return "target dropped"
    if any((d / f"{tid}-{s}.md").exists() for d in (_run.QUEUE, _run.TAKEN, _run.DONE) for s in ("cont", "retry", "rq")):
        return "superseded by its -cont, -retry or -rq"
    if tid.startswith("rv"):
        target, branch = rv_target(tid), reviewed_branch(tid, cwd)
        repo = _run.git(cwd, "rev-parse", "--show-toplevel") or cwd
        if branch and _run.git(repo, "rev-list", "--count", f"{_run.land_ready.base_of(repo)}..{branch}") == "0":
            return "reviewed branch has no commits ahead"
        own = _run.land_ready.config.review_rule()[0] and tid.startswith(("rv-", "rv2-"))   # two reviews: each one's own verdict ends it, not the other's
        done = _run.land_ready.verdict(tid.split("-")[0], target, _run.ROOT, dir_names(_run.OUT)) != "none" if own else target and review_verdict_seen(target, cwd, branch)
        if target and done and not re_review_due(tid, cwd, body):
            return "review verdict already exists"
    seen = nochange_seen().get(brief_key(cwd, body))
    if seen and seen == _run.git(cwd, "rev-parse", "HEAD"):
        return "no-change on this base before"
    return None
