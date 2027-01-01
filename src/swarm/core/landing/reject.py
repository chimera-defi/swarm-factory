"""Rejected work the lander must never pick up again: a branch whose PR was closed unmerged, whose merge was reverted,
whose job was dropped rejected:<reason>, or whose content matches any of those under a new branch name. A rejection stands
until someone re-queues the work: a queued or running continuation of the rejected job family clears it."""
import concurrent.futures, functools, hashlib, json, os, pathlib, re, subprocess, time

from swarm.core import history as _history
from swarm.core.paths import json_load, json_save
from swarm.core.landing import proof as _proof, restack, state as _state

_REVERT_MSG = re.compile(r"(?m)^This reverts commit ([0-9a-f]{40})\b")
_CONT_SUF = re.compile(r"(-cont|-retry|-rq\d*|-again\d*)+$")
GH = "gh"
CLOSED_S = 1800   # the merge itself still asks about its one branch
REJECT_ID_WORKERS = 4


def _parallel(jobs):
    import contextvars
    jobs = list(jobs)
    if len(jobs) < 2: return [job() for job in jobs]
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(min(REJECT_ID_WORKERS, len(jobs))) as pool:
        return list(pool.map(lambda job: ctx.copy().run(job), jobs))


def _run(repo, *a, timeout=60):
    return _state.git_text(repo, *a, timeout=timeout)


def gh_run(repo, *args, timeout=20):
    try:
        r = subprocess.run([GH, *args], cwd=str(repo), capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout or ""
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return 127, ""


def pr_state(repo, branch):
    """The PR state whose head is this branch, or "" when there is none or gh cannot say. One API call: for one branch, never in a loop."""
    rc, out = gh_run(repo, "pr", "view", branch, "--json", "state", "-q", ".state")
    return out.strip() if rc == 0 and out.strip() else ""


def closed_heads(root, repo, url):
    """Branch names whose newest PR was closed unmerged and that have none open: one list call per repo, kept on disk for every process.
    A call per branch used the account's 5,000 GitHub calls an hour and hung the tick. When gh fails the last list stands."""
    f = pathlib.Path(root) / "pr_closed" / (hashlib.sha1(url.encode()).hexdigest()[:16] + ".json")
    got = json_load(f, {})
    if time.time() - got.get("at", 0) < CLOSED_S: return set(got["closed"])
    rc, out = gh_run(repo, "pr", "list", "--state", "all", "--limit", "3000", "--json", "headRefName,state,number,isCrossRepository", timeout=120)
    try: prs = json.loads(out) if rc == 0 else None
    except ValueError: prs = None
    if prs is None: closed, at = got.get("closed", []), time.time() - CLOSED_S + 300   # ask again in 5 min
    else:
        last = {p["headRefName"]: p["state"] for p in sorted(prs, key=lambda p: (p["state"] == "OPEN", p["number"])) if not p["isCrossRepository"]}
        closed, at = sorted(b for b, s in last.items() if s == "CLOSED"), time.time()
    try: f.parent.mkdir(exist_ok=True); json_save(f, {"at": at, "url": re.sub(r"(?<=://)[^/@]*@", "", url), "closed": closed})
    except OSError: pass   # two passes wrote at once: either list is good
    return set(closed)


def _ids(text):
    try:
        r = subprocess.run(["git", "patch-id", "--stable"], input=text, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {l.split()[0] for l in r.stdout.splitlines() if l.split()[:1]}


def whole_ids(repo, a, b):
    """Patch id of the whole diff a...b: a squashed copy of the same change carries the same id."""
    text = _run(repo, "diff", f"{a}...{b}", timeout=300)
    return _ids(text) if text else set()


def log_ids(repo, a, b):
    """Per-commit patch ids of a..b: a rebased or cherry-picked copy of the same change matches commit by commit."""
    text = _run(repo, "log", "-p", "--format=commit %H", f"{a}..{b}", timeout=300)
    return _ids(text) if text else set()


@functools.lru_cache(maxsize=20000)
def _tip_ids(repo, base, tip):
    return frozenset(log_ids(repo, base, tip) | whole_ids(repo, base, tip))


def branch_ids(repo, main, tip):
    """Content ids of what tip adds to main; kept by commit, so a pass reads each branch once."""
    base = _run(repo, "merge-base", main, tip)
    return _tip_ids(str(repo), base, tip) if base else frozenset()


class Rejections:
    """One repo's rejection facts, read once per call."""

    def __init__(self, root, repo, main):
        self.root, self.repo, self.main = pathlib.Path(root), str(repo), main or "main"
        self.drop = {}          # branch name -> reason, newest rejected drop row wins
        self.drop_ids = set()   # content ids of the dropped-rejected branches
        self.reverts = set()    # commits a later revert took out, and the branch tips the reverted merges brought in
        self.revert_ids = set() # content ids of the reverts themselves
        self.closed_ids = None   # branch -> content ids, read on first use
        url = _run(self.repo, "remote", "get-url", "origin")
        self.gh_ok = bool(url) and "github" in (url or "").lower()
        self.closed = closed_heads(self.root, self.repo, url) if self.gh_ok else set()
        self.refs = dict(reversed(l.split(" ", 1)) for l in _run(self.repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/", "refs/archive/").splitlines())
        self._drop_rows()
        self._reverts()

    def _drop_rows(self):
        newest = {}
        try: lines = (self.root / "dropped.tsv").read_text(errors="replace").splitlines()
        except OSError: return
        for line in lines:
            c = line.split("\t")
            if not c or not c[0].strip() or c[0].strip() == "-": continue
            kind, _t = _history.parse_why(c[1] if len(c) > 1 else "")
            newest[c[0].strip()] = (kind, c[1] if len(c) > 1 else "")   # later rows append: the newest record decides
        jobs = []
        for name, (kind, why) in newest.items():
            if kind != "rejected": continue
            self.drop[name] = why
            for ref in (name if name.startswith("refs/") else f"refs/heads/{name}", f"refs/archive/{name.removeprefix('refs/heads/')}"):
                if tip := self.refs.get(ref):
                    jobs.append(lambda tip=tip: branch_ids(self.repo, self.main, tip))
                    break
        for ids in _parallel(jobs): self.drop_ids |= ids

    def _reverts(self):
        rc, text = _state.git_output(self.repo, "log", self.main, "--format=%H%x1f%B%x1e", timeout=300)
        if rc: return
        revs = []
        for chunk in text.split("\x1e"):
            sha, _, msg = chunk.partition("\x1f")
            sha = sha.strip()
            if not sha: continue
            targets = _REVERT_MSG.findall(msg or "")
            if targets:
                self.reverts.update(targets)
                revs.append(sha)
        rc, text2 = _state.git_output(self.repo, "log", self.main, "--merges", "--format=%H %P", timeout=300)
        tips, forks = set(), {}
        if rc == 0:
            for line in text2.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[0] in self.reverts:
                    tips.update(parts[2:]); forks[parts[0]] = parts[1]
        self.reverts |= tips
        jobs = []
        for line in (text2 or "").splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0] in forks:
                for tip in parts[2:]:
                    if tip: jobs.append(lambda fork=forks[parts[0]], tip=tip: log_ids(self.repo, fork, tip) | whole_ids(self.repo, fork, tip))
        for sha in list(self.reverts):
            if _proof._rev(self.repo, sha + "^") and not _proof._rev(self.repo, sha + "^2"):
                jobs.append(lambda sha=sha: log_ids(self.repo, sha + "^", sha) | _ids(_run(self.repo, "diff", sha + "^", sha, timeout=120)))
        for ids in _parallel(jobs): self.revert_ids |= ids

    def closed_pr_ids(self, but=""):
        """Content of the branches whose PR was closed; not that of `but` itself, whose own PR state already decided."""
        if self.closed_ids is None:
            tips = {n: self.refs.get(f"refs/heads/{n}") for n in self.closed - {self.main.split("/")[-1], "main", "master"}}
            items = sorted((n, tip) for n, tip in tips.items() if tip)
            jobs = [lambda tip=tip: branch_ids(self.repo, self.main, tip) for _, tip in items]
            self.closed_ids = dict(zip((n for n, _ in items), _parallel(jobs)))
        return frozenset().union(*(ids for n, ids in self.closed_ids.items() if n != but))

    def drop_why(self, branch):
        name = branch.removeprefix("refs/heads/")
        for b, why in self.drop.items():
            if b == name or b.removeprefix("lane/") == name.removeprefix("lane/"): return why
        return ""

    def requeued(self, branch):
        tid = branch.removeprefix("lane/").removesuffix("-swarm")
        base = _CONT_SUF.sub("", tid)
        for d in ("queue", "taken"):
            p = self.root / d
            if not p.is_dir(): continue
            try: names = os.listdir(p)
            except OSError: continue
            for n in names:
                stem = n[:-3] if n.endswith(".md") else n
                rest = stem[len(base):] if stem.startswith(base) else ""
                if rest and _CONT_SUF.fullmatch(rest): return True
        return False


_CACHE = {}   # (root, repo, main) -> (Rejections, read time, input fingerprint)


def _file_sig(path):
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0


def _facts(root, repo, main):
    key = (str(root), str(repo), main)
    root = pathlib.Path(root)
    url = _run(repo, "remote", "get-url", "origin")
    closed = root / "pr_closed" / (hashlib.sha1(url.encode()).hexdigest()[:16] + ".json") if url else root / "pr_closed" / "-"
    refs = _pass_refs_listing(repo)   # one for-each-ref per repo per pass, else the direct read
    stamp = (_file_sig(root / "dropped.tsv"), _run(repo, "rev-parse", main), hashlib.sha1(refs.encode()).hexdigest(), url,
             _file_sig(closed), int(time.time() // CLOSED_S), _file_sig(root / "queue"), _file_sig(root / "taken"))
    got = _CACHE.get(key)
    if got and got[2] == stamp: return got[0]
    r = Rejections(root, repo, main)
    _CACHE[key] = (r, time.time(), stamp)
    return r


def _pass_refs_listing(repo):
    """refs/heads and refs/archive as 'refname objectname' lines, from the pass's one read per repo when it is active."""
    try:
        from swarm.core.landing.proof import pass_view
    except Exception:
        pass_view = None
    view = pass_view() if pass_view is not None else None
    if view is None:
        return _run(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/", "refs/archive/")
    refs = view.repo_refs(str(repo))
    if refs is None:
        return _run(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/", "refs/archive/")
    out = []
    for name, (sha, _typ) in refs.items():
        if name.startswith("refs/heads/") or name.startswith("refs/archive/"):
            out.append(f"{name} {sha}")
    return "\n".join(sorted(out))


def rejected(root, repo, branch, main=None, tip=None, ask=False):
    """(True, reason) when this branch is rejected work the lander must not pick up again. ask: read this branch's PR now, for the merge itself."""
    repo, branch = str(repo), str(branch)
    main = main or restack.default_branch(repo) or "main"
    r = _facts(root, repo, main)
    if r.requeued(branch): return False, ""
    why = r.drop_why(branch)
    if why: return True, f"job dropped rejected:{why}"
    tip = tip or _proof._rev(repo, f"refs/heads/{branch}") or _proof._rev(repo, branch)
    if not tip: return False, ""
    if r.gh_ok and ((ask and pr_state(repo, branch) or (branch in r.closed and "CLOSED")) == "CLOSED"): return True, "its PR was closed unmerged"
    if tip in r.reverts: return True, "its merge was reverted"
    if not (r.revert_ids or r.drop_ids or r.closed): return False, ""
    ids = branch_ids(repo, main, tip)
    if ids & r.revert_ids: return True, "same content as reverted work under a new branch name"
    if ids & r.drop_ids: return True, "same content as rejected work under a new branch name"
    if ids & r.closed_pr_ids(branch): return True, "same content as a PR closed unmerged under a new branch name"
    return False, ""
