"""Run a box job: snapshot/bundle a worktree, run the job, and bring branches, patch and files back."""
from __future__ import annotations

import base64, copy, fcntl, hashlib, json, os, pathlib, re, shlex, shutil, subprocess, sys, tempfile, time

from swarm.core import secrets
from swarm.core.landing import restack as rebase
from . import devin
from .agent37 import repo_key


_BRANCH = re.compile(r"(?:(?<=\.\.)|(?<![A-Za-z0-9_./-]))lane/[A-Za-z0-9_-]+(?:[./][A-Za-z0-9_-]+)*")
EXCL = "-- . ':(exclude)*.egg-info' ':(exclude)node_modules' ':(exclude).venv' ':(exclude)__pycache__' ':(exclude)*.pyc' ':(exclude).pytest_cache'"
SNAP_CACHE, SNAP_LOCKS = pathlib.Path("/var/tmp/swarm-snap-cache"), pathlib.Path("/var/tmp")
BOX_SAMPLER = """import os, sys, time
pid, t0 = int(sys.argv[1]), int(sys.argv[2])
hz, page = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE") // 1024
peak, cpu = 0, 0.0
def alive(p):
    try: return open("/proc/%d/stat" % p).read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError): return False
while alive(pid):
    kids = {}
    for d in os.listdir("/proc"):
        if not d.isdigit(): continue
        try:
            f = open("/proc/%s/stat" % d).read().rsplit(")", 1)[1].split()
            kids.setdefault(int(f[1]), []).append(int(d))
        except (OSError, IndexError, ValueError): pass
    todo, live = [pid], set()
    while todo:
        q = todo.pop()
        if q in live: continue
        live.add(q); todo.extend(kids.get(q, ()))
    rss, c = 0, 0
    for q in live:
        try:
            f = open("/proc/%d/stat" % q).read().rsplit(")", 1)[1].split()
            rss += int(open("/proc/%d/statm" % q).read().split()[1]) * page
            c += int(f[11]) + int(f[12]) + int(f[13]) + int(f[14])
        except (OSError, IndexError, ValueError): pass
    peak, cpu = max(peak, rss), max(cpu, c / hz)
    time.sleep(1)
print("box-resources mem_kb=%d cpu_s=%.2f t0=%d" % (peak, cpu, t0))
"""


def _git(d, *a, **k):
    return subprocess.run(["git", "-C", str(d), *a], capture_output=True, **k)


def _has(tree, ref):
    return _git(tree, "show-ref", "--verify", "--quiet", ref).returncode == 0


def cleanup_snaps(tmp=None):
    """Remove only this code's PID-tagged snapshot directories whose owner is gone."""
    for p in (tmp or pathlib.Path(tempfile.gettempdir())).glob("snap-*"):
        m = re.fullmatch(r"snap-(\d+)-[A-Za-z0-9_]+", p.name)
        if not m or not p.is_dir(): continue
        try: os.kill(int(m[1]), 0)
        except ProcessLookupError: shutil.rmtree(p, ignore_errors=True)
        except PermissionError: pass


SNAP_LOAD_WAIT_S = 60


def _snap_slot(load_stop, other_running):
    """One of two snapshot slots; a loaded host delays a snapshot by at most SNAP_LOAD_WAIT_S (a box run takes load off)."""
    start = time.monotonic(); deadline = start + 600
    while True:
        while load_stop is not None and os.getloadavg()[0] > load_stop and other_running and other_running():
            if time.monotonic() >= start + SNAP_LOAD_WAIT_S: break
            time.sleep(1)
        for n in range(2):
            f = open(SNAP_LOCKS / f".swarm-snap-{n}.lock", "a")
            try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: f.close(); continue
            return f
        if time.monotonic() >= deadline: raise RuntimeError("snapshot wait exceeded 600s")
        time.sleep(.2)


def _listed(path):
    """ref -> sha for the refs a bundle actually carries (a ref whose tip is already in the prerequisite is not listed)."""
    out = subprocess.run(["git", "bundle", "list-heads", str(path)], capture_output=True, text=True, check=True).stdout
    return {ref: sha for sha, ref in (line.split() for line in out.splitlines())}


def _bundles(tree, snap, branches):
    g = lambda *a: _git(tree, *a, text=True, check=True).stdout.strip()
    main_ref = next((r for r in ("refs/heads/main", "refs/heads/master") if _has(tree, r)), None)
    if not main_ref: raise RuntimeError("no main branch")
    main = g("rev-parse", main_ref); common = g("rev-parse", "--path-format=absolute", "--git-common-dir")
    key = hashlib.sha1(common.encode()).hexdigest()[:16]
    SNAP_CACHE.mkdir(parents=True, exist_ok=True)
    want = [r for r in ("refs/heads/main", "refs/heads/master") if _has(tree, r)]
    cached = SNAP_CACHE / f"{key}-{'-'.join(g('rev-parse', r) for r in want)}.bundle"
    if cached.exists() and _git(tree, "bundle", "verify", str(cached)).returncode: cached.unlink()
    if not cached.exists():
        tmp = SNAP_CACHE / f".{key}-{os.getpid()}-{time.time_ns()}.tmp"
        try:
            subprocess.run(["git", "-c", "pack.threads=2", "-C", str(tree), "bundle", "create", "-q", str(tmp), *want], capture_output=True, check=True)
            os.replace(tmp, cached)
        finally: tmp.unlink(missing_ok=True)
    base_refs = [r for r in want if r in _listed(cached)]
    base = snap / "base.bundle"
    try: os.link(cached, base)
    except OSError: shutil.copyfile(cached, base)
    cached.touch()
    for p in sorted(SNAP_CACHE.glob(f"{key}-*.bundle"), key=lambda p: p.stat().st_mtime, reverse=True)[2:]: p.unlink(missing_ok=True)
    refs = ["HEAD", *(f"refs/heads/{b}" for b in dict.fromkeys(branches) if b not in ("main", "master") and _has(tree, f"refs/heads/{b}"))]
    def in_main(sha): return _git(tree, "merge-base", "--is-ancestor", sha, main).returncode == 0
    merged = {r: s for r in refs[1:] if (s := g("rev-parse", r)) != main and in_main(s)}   # already merged: main's history carries it, a ref update is enough
    refs = [r for r in refs if r not in merged]
    tmp = []
    try:
        for i, t in enumerate(dict.fromkeys(branches)):
            if t in ("main", "master") or _has(tree, f"refs/heads/{t}"): continue
            sha = _git(tree, "rev-parse", "--verify", "-q", f"{t}^{{commit}}", text=True).stdout.strip()
            if not sha: continue
            ref = f"refs/swarm-review/{os.getpid()}-{time.time_ns()}-{i}-{sha[:12]}"
            if _git(tree, "update-ref", ref, sha).returncode == 0: tmp.append(ref); refs.append(ref)
        tips = {r: g("rev-parse", r) for r in refs}
        depth = 50
        for sha in [*tips.values(), *merged.values()]:
            if sha == main or _git(tree, "merge-base", "--is-ancestor", main, sha).returncode == 0: continue   # at or ahead of main: main's tip is enough
            base_sha = sha if in_main(sha) else _git(tree, "merge-base", main, sha, text=True).stdout.strip()
            if not base_sha: raise RuntimeError("branch shares no history with main")
            depth = max(depth, int(g("rev-list", "--count", f"{base_sha}..main")) + 1)
        delta = snap / "delta.bundle" if any(sha != main for sha in tips.values()) else None
        if delta:
            made = _git(tree, "bundle", "create", "-q", str(delta), *refs, f"^{main}")
            if made.returncode and b"empty bundle" in made.stderr: delta, delta_refs = None, []   # every ref sits at or below main
            else: made.check_returncode(); listed = _listed(delta); delta_refs = [r for r in refs if r in listed]
        else: delta_refs = []
        at_main = [r for r in refs if r not in delta_refs]
        for r in at_main:
            if tips[r] != main and not in_main(tips[r]): raise RuntimeError("named branch is neither in the delta nor at main")   # an old tip is in main's history
    finally:
        for r in tmp: _git(tree, "update-ref", "-d", r)
    return dict(base=base, delta=delta, main_ref=main_ref, main_sha=main, base_refs=base_refs, delta_refs=[r for r in delta_refs if r != "HEAD"], head_in_delta="HEAD" in delta_refs, depth=depth, at_main={**{r: tips[r] for r in at_main if r != "HEAD"}, **merged}, review=bool(tmp or merged))   # review: an old tip needs full history


def named_branches(text):
    """lane/<name> branches a brief names, unique, in order."""
    return list(dict.fromkeys(_BRANCH.findall(text or "")))


_REV = re.compile(r"commits\s+([\w./-]+)\.\.([\w./-]+)")
_REF = re.compile(r"refs/heads/lane/[A-Za-z0-9_-]+(?:[./][A-Za-z0-9_-]+)*")


def review_revs(text):
    """Commit endpoints a review brief names ('commits BASE..TIP'): both sides, unique, in order, HEAD skip."""
    return list(dict.fromkeys(r for a, b in _REV.findall(text or "") for r in (a.strip("."), b.strip(".")) if r and r != "HEAD"))


HEADS = "{ git symbolic-ref -q HEAD || echo -; git rev-parse HEAD; git for-each-ref --format='%(objectname) %(refname)' refs/heads; } | base64 -w0"
INLINE = 65_000   # bytes of patch + files that come back in the call that makes them


def _heads(b64):
    """(HEAD ref or "-", {ref: sha} of the box repo's branches, HEAD sha) from the output of HEADS."""
    lines = base64.b64decode(b64).decode(errors="replace").splitlines()
    return lines[0], {n: s for s, n in (l.split(" ", 1) for l in lines[2:]) if re.fullmatch("[0-9a-f]{40}", s)}, lines[1].strip()


def _bring_refs(b, did, w, tid, tree_path, branch, head, before, got, history, heads=None):
    """Fill got with moved/new lane/* branches, bundle, excl, boot and from_job; returns (box HEAD ref, HEAD carries own work)."""
    has = lambda s: _git(tree_path, "cat-file", "-e", f"{s}^{{commit}}").returncode == 0
    if heads is not None: at, after, sha = heads
    else:
        for last in (False, True):
            try: at, after, sha = _heads(b.drs(did, f"cd {w} && echo '<<<'$({HEADS})'>>>'", 60)[1]); break
            except Exception:
                if last: raise
    mine = f"refs/heads/{branch}"
    own = after.get(mine) if at == mine and after.get(mine) and after.get(mine) != before.get(mine) and after.get(mine) != head else None
    fresh = lambda s: bool(s) and s != head and s not in before.values() and not has(s)
    own_head = at != mine and fresh(sha) and ((at == "-") or (at not in before and at in after))
    own_branch = None
    if not own and at == mine and after.get(mine) in {before.get(mine), head}:
        cand = [(n, s) for n, s in after.items() if n != mine and n not in before and fresh(s)]
        if len(cand) == 1: own_branch = cand[0]
    own_tip = own or (sha if own_head else None) or (own_branch[1] if own_branch else None)
    moved = {n: (before.get(n), s) for n, s in after.items() if n.startswith("refs/heads/lane/") and s != before.get(n) and not (n == mine and at == mine) and not (n not in before and (s in before.values() or has(s)))}   # a new name on an old commit is no work
    got["unnamed"] = [n[11:] for n in moved if not _REF.fullmatch(n)]
    got["seen"] = bool(moved)
    moved = {n: v for n, v in moved.items() if _REF.fullmatch(n)}
    tip, carries = after.get(at), False
    idle = at != mine and at not in before and bool(tip) and (tip in before.values() or has(tip))
    if not idle and at != mine and at not in before and at in after:
        carries = b.drs(did, f"cd {w} && git merge-base --is-ancestor $(git rev-parse -q --verify {shlex.quote(mine)} || cat /tmp/{tid}.base) HEAD; echo '<<<'$?'>>>'", 60)[1].strip() == "0"
        if carries: moved.pop(mine, None)
    from_job = bool(history and not own_head and at != mine and mine in after and not carries and (sha in before.values() or sha == after[mine] or sha in {v[1] for v in moved.values()} or has(sha)))
    if from_job: moved.pop(mine, None)
    got["moved"], got["from_job"] = {n[11:]: v for n, v in moved.items()}, from_job
    if own_tip: got["own"] = {"tip": own_tip}
    if not moved and not own_tip: return at, carries
    if before.get(mine, head) != head: got["boot"] = before[mine]
    got["excl"] = sorted({head, *(s for s in before.values() if has(s))})
    f = f"/tmp/{tid}.bundle"
    extra = (["HEAD"] if at == "-" else [at]) if own_head else ([own_branch[0]] if own_branch else [])
    refs = list(dict.fromkeys([*moved, *([mine] if own else []), *extra]))
    size = devin.size_reply(b.drs, did, f"cd {w} && git bundle create -q {f} {shlex.join([*refs, *('^' + s for s in got['excl'])])} >/dev/null 2>&1; echo '<<<'$(cat {f} 2>/dev/null | wc -c)'>>>'", 300, f"bundle creation {f}")
    cap = getattr(b, "MAX_IN", devin.MAX_IN)
    if cap is not None and size > cap:
        if moved: got["error"] = f"bundle {size} bytes over {cap}"
        else: got.pop("own", None)
    elif size: got["bundle"] = b.get(did, f)
    elif own_tip: got.pop("own", None)
    return at, carries


def _parked(jid, name):
    return f"refs/swarm-box/{re.sub(r'[^A-Za-z0-9_-]', '-', jid)}/{name}"


def park_refs(repo, jid, got, secrets=()):
    """Store moved lane/* tips at refs/swarm-box/<job>/<branch> without moving host branches and return (pa."""
    g = lambda *a, d=repo: _git(d, *a)
    out = lambda *a, d=repo: g(*a, d=d).stdout.decode(errors="replace").strip()
    moved, excl, own_tip = got.get("moved", {}), got.get("excl", []), (got.get("own") or {}).get("tip")
    lost = ([got["error"]] if got.get("error") else []) + [f"{n} (branch name not accepted)" for n in got.get("unnamed", ())]
    done, moves = [], {}
    for r in out("for-each-ref", "--format=%(refname)", _parked(jid, "")).split(): g("update-ref", "-d", r)
    own_ref = f"refs/swarm-own/{re.sub(r'[^A-Za-z0-9_-]', '-', jid)}"
    g("update-ref", "-d", own_ref)
    if not moved and not own_tip: return done, lost, moves
    with tempfile.TemporaryDirectory(prefix="boxrefs-") as tmp:
        side = pathlib.Path(tmp) / "side.git"
        subprocess.run(["git", "init", "-q", "--bare", str(side)], capture_output=True, check=True)
        (side / "objects/info/alternates").write_text(out("rev-parse", "--path-format=absolute", "--git-common-dir") + "/objects\n")
        for s in excl: g("update-ref", f"refs/excl/{s}", s, d=side)
        if got.get("bundle"):
            (pathlib.Path(tmp) / "b").write_bytes(got["bundle"])
            r = g("bundle", "unbundle", f"{tmp}/b", d=side)
            if r.returncode: lost.append("bundle unreadable: " + r.stderr.decode(errors="replace").strip()[:120])
        ok = lambda s: g("cat-file", "-e", f"{s}^{{commit}}", d=side).returncode == 0
        have = {n: new for n, (_, new) in moved.items() if ok(new)}
        lost += [f"{n} {moved[n][1][:12]} not returned" for n in moved if n not in have]
        own_ok = bool(own_tip) and ok(own_tip)
        if not have and not own_ok: return done, lost, moves
        text = g("log", "-p", "-m", "--binary", "--text", "--format=%B", *have.values(), *([own_tip] if own_ok else ()), "--not", *excl, d=side).stdout if secrets else b""
        if any(s.encode() in text for s in secrets): raise RuntimeError("key in box result")
        vals = [*have.values(), *([own_tip] if own_ok else ())]
        for i, new in enumerate(vals): g("update-ref", f"refs/new/{i}", new, d=side)
        r = g("fetch", "-q", "--no-tags", "--no-write-fetch-head", str(side), *(f"refs/new/{i}" for i in range(len(vals))))
        if r.returncode: return done, lost + ["fetch failed: " + r.stderr.decode(errors="replace").strip()[:120]], moves
        if own_ok: g("update-ref", own_ref, own_tip)
    for name, new in have.items():
        boot = got.get("boot") and g("merge-base", "--is-ancestor", got["boot"], new).returncode == 0
        if g("update-ref", _parked(jid, name), new).returncode: lost.append(f"{name} {new[:12]} could not be stored"); continue
        done.append(f"{name}@{new[:12]}" + (" (holds the box setup commit)" if boot else ""))
        if not boot: moves[name] = (moved[name][0], new)
    return done, lost, moves


def own_worth(tree_path, got):
    """True when the box's own-branch commits are more than one or include a merge: worth replaying as comm."""
    tip = (got.get("own") or {}).get("tip")
    if not tip: return False
    g = lambda *a: _git(tree_path, *a, text=True)
    head = g("rev-parse", "HEAD").stdout.strip()
    if not head or _git(tree_path, "merge-base", "--is-ancestor", head, tip).returncode != 0: return False
    try:
        if int(g("rev-list", "--count", f"{head}..{tip}").stdout.strip() or 0) > 1: return True
        return int(g("rev-list", "--merges", "--count", f"{head}..{tip}").stdout.strip() or 0) > 0
    except ValueError: return False


def adopt_own(tree_path, jid, got):
    """Move the job branch to the box's own-branch commits, keeping merge history; False when boot is in it."""
    tip, boot = (got.get("own") or {}).get("tip"), got.get("boot")
    if not tip: return False
    g = lambda *a: _git(tree_path, *a)
    if g("cat-file", "-e", f"{tip}^{{commit}}").returncode: return False
    if boot and g("cat-file", "-e", f"{boot}^{{commit}}").returncode == 0 and g("merge-base", "--is-ancestor", boot, tip).returncode == 0: return False
    head = g("rev-parse", "HEAD").stdout.decode().strip()
    if not head or g("merge-base", "--is-ancestor", head, tip).returncode != 0: return False
    if g("status", "--porcelain").stdout.strip(): return False
    return g("reset", "--hard", tip).returncode == 0


def drop_own(repo, jid):
    _git(repo, "update-ref", "-d", f"refs/swarm-own/{re.sub(r'[^A-Za-z0-9_-]', '-', jid)}")


def promote_refs(repo, jid, moves, job_branch, busy=lambda b: False):
    """The only code that moves a host lane/* branch for an accepted job; moves only while the tip is the o."""
    g = lambda *a: _git(repo, *a)
    done, left = [], []
    for name, (old, new) in moves.items():
        ref = f"refs/heads/{name}"
        cur = g("rev-parse", "-q", "--verify", ref).stdout.decode().strip() or None
        ok = cur == new
        if not ok and not rebase.worktree_of(repo, name)[0] and name != job_branch and cur == old and not busy(name):
            if old: g("update-ref", f"refs/swarm-rebased/box-{old[:12]}/{name}", old)
            ok = g("update-ref", ref, new, old or "0" * 40).returncode == 0
        if ok: g("update-ref", "-d", _parked(jid, name), new)
        (done if ok else left).append(name)
    return done, left


def prepare(tree_path, backend, paths="", extra_paths=(), branches=(), history=None, load_stop=None, other_running=None):
    b = backend
    keep = ["deps/apt.txt", "requirements.txt", "package.json", "package-lock.json", "pyproject.toml", "uv.lock", ".python-version"]
    want = [*shlex.split(paths), *extra_paths]
    have = list(dict.fromkeys(p for p in want if _git(tree_path, "cat-file", "-e", f"HEAD:{p}").returncode == 0))
    if have: have += [p for p in keep if _git(tree_path, "cat-file", "-e", f"HEAD:{p}").returncode == 0]
    cap = getattr(b, "MAX_IN", devin.MAX_IN)
    snap = tempfile.TemporaryDirectory(prefix=f"snap-{os.getpid()}-")
    history = (cap is None and not have) if history is None else (cap is None and not have and history)
    head = _git(tree_path, "rev-parse", "HEAD", text=True, check=True).stdout.strip()
    tar, big, kind, bs = None, False, "archive", None
    slot = _snap_slot(load_stop, other_running) if cap is None else None
    try:
        if cap is None and history:
            try:
                bs = _bundles(tree_path, pathlib.Path(snap.name), branches)
                tar = bs["base"]
                big = tar.stat().st_size + (bs["delta"].stat().st_size if bs["delta"] else 0) > getattr(b, "CACHE_MIN", 0)
                kind = "bundles"
            except Exception as e:
                why = " ".join(secrets.scrub(str(e)).split())[:200]
                print(f"box snapshot: bundle snapshot failed, full pack fallback: {type(e).__name__}: {why}", file=sys.stderr, flush=True)
                tar, bs = pathlib.Path(snap.name) / "snap.tgz", None
                repo = pathlib.Path(snap.name) / "repo"
                subprocess.run(["git", "init", "-q", "-b", "swarm-snapshot", str(repo)], capture_output=True, check=True)
                uri = pathlib.Path(tree_path).resolve().as_uri()
                pull = ["git", "-C", str(repo), "fetch", "-q", "--upload-pack", "git -c pack.threads=2 upload-pack", "--depth", "50", "--no-tags", uri]
                subprocess.run([*pull, "HEAD:refs/swarm/head"], capture_output=True, check=True)
                refs = [f"refs/heads/{x}:refs/heads/{x}" for x in dict.fromkeys(("main", "master", *branches)) if _has(tree_path, f"refs/heads/{x}")]
                if refs: subprocess.run([*pull, *refs], capture_output=True, check=True)
                subprocess.run(["tar", "cf", str(tar), "-C", str(repo), ".git"], capture_output=True, check=True)
                big = tar.stat().st_size > getattr(b, "CACHE_MIN", 0); kind = "full"
        elif cap is None:
            tar = pathlib.Path(snap.name) / "snap.tgz"
            subprocess.run(["git", "-C", tree_path, "archive", "--format=tar.gz", "-o", str(tar), "HEAD", *(["--", *have] if have else [])], capture_output=True, check=True)
        else:
            tar = _git(tree_path, "archive", "--format=tar.gz", "HEAD", *(["--", *have] if have else []), check=True).stdout
    finally:
        if slot: slot.close()
    return dict(snap=snap, tar=tar, bundles=bs, history=history, head=head, have=have, big=big, kind=kind, cap=cap)


def _safe_diff(tid, only, ref="HEAD", tree=False, base_ref=None):
    """Patch from base to HEAD (or ref): merge-tree when the work does not descend from base instead of reverting newer main."""
    if tree:
        pick = f"git merge-base --is-ancestor {base_ref} {ref} 2>/dev/null && base={base_ref}; " if base_ref else ""
        return (f"base=$(cat /tmp/{tid}.base); {pick}if git merge-base --is-ancestor \"$base\" {ref} 2>/dev/null; then git diff --binary \"$base\" {ref} {only} > /tmp/{tid}.patch; "
                f"else box=$(git commit-tree \"$(git rev-parse {ref}^{{tree}})\" -p {ref} -m wip) && t=$(git merge-tree --write-tree \"$base\" \"$box\") && git diff --binary \"$base\" \"$t\" {only} > /tmp/{tid}.patch; fi")
    return (f"base=$(cat /tmp/{tid}.base); if git merge-base --is-ancestor \"$base\" {ref} 2>/dev/null; then git diff --cached --binary \"$base\" {only} > /tmp/{tid}.patch; "
            f"else box=$(git commit-tree \"$(git write-tree)\" -p {ref} -m wip) && t=$(git merge-tree --write-tree \"$base\" \"$box\") && git diff --binary \"$base\" \"$t\" {only} > /tmp/{tid}.patch; fi")


def _boot(b, did, tid, tree_path, cmd, paths, extra_paths, branches, history, snapshot, lane_refs, step, beat):
    """Snapshot, upload and set up the box repo of one job; returns what its run and collection need, all of it plain JSON."""
    drs, put = b.drs, b.put
    s = snapshot or prepare(tree_path, b, paths, extra_paths, branches, history)
    snap, tar, history, head, have, big, cap, bs = (s[k] for k in ("snap", "tar", "history", "head", "have", "big", "cap", "bundles"))
    delta = bs["delta"] if bs else None
    cache = None if bs and bs.get("review") else getattr(b, "CACHE", None) if history else None
    base = ""
    if cache:
        cache = f"{cache}/{repo_key(tree_path)}"
        base = drs(did, f'b=$(git -C {cache} rev-parse -q --verify refs/heads/cache 2>/dev/null); s=$(git -C {cache} rev-parse --is-shallow-repository 2>/dev/null); [ -n "$b" ] && [ "$s" = false ] && echo "<<<$b>>>" || echo "<<<>>>"', 60)[1].strip()
        if not (re.fullmatch("[0-9a-f]{40}", base) and _git(tree_path, "merge-base", "--is-ancestor", base, "HEAD").returncode == 0): base = ""
        if base and any(_has(tree_path, f"refs/heads/{n}") for n in branches): base = ""
        if base and s["kind"] == "archive": base = ""
        if base:
            new = [l.split() for l in _git(tree_path, "rev-list", "--parents", f"{base}..HEAD", text=True, check=True).stdout.splitlines()]
            have_c = {base, *(c[0] for c in new)}
            if any(x not in have_c for c in new for x in c[1:]): base = ""
        if base:
            tar, delta = None, None
            if base != head:
                tar = pathlib.Path(snap.name) / "since.bundle"
                _git(tree_path, "bundle", "create", "-q", str(tar), "HEAD", f"^{base}", check=True)
    for lim in (1_000_000, 200_000, 50_000) if cap is not None else ():
        if len(tar) <= cap: break
        ls = _git(tree_path, "ls-tree", "-r", "-l", "-z", "HEAD", *(["--", *have] if have else []), check=True).stdout.decode(errors="replace")
        keepf = [e.split("\t", 1)[1] for e in ls.split("\0") if "\t" in e and e.split("\t", 1)[0].split()[-1].isdigit() and int(e.split("\t", 1)[0].split()[-1]) <= lim]
        tar = subprocess.run(["git", "-C", tree_path, "archive", "--format=tar.gz", "HEAD", "--", *keepf], capture_output=True, check=True, env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"}).stdout
    if cap is not None and len(tar) > cap: raise RuntimeError(f"snapshot {len(tar)} bytes over {cap}")
    w = f"/tmp/job-{tid}"
    step("snapshot")
    with snap:
        if tar is not None and not put(did, f"/tmp/{tid}.tgz", tar): raise RuntimeError("upload size mismatch")
        if delta is not None and not put(did, f"/tmp/{tid}.delta", delta): raise RuntimeError("upload size mismatch")
    beat(did); step("upload")
    branch = _git(tree_path, "symbolic-ref", "-q", "--short", "HEAD", text=True).stdout.strip() or "swarm"
    setup = f"git checkout -qf -B {shlex.quote(branch)} refs/swarm/head" if history else "git init -q && git add -A -f && git -c user.email=s@s -c user.name=s commit -qm base"
    unpack = f"tar xf /tmp/{tid}.tgz --no-same-owner -C {w} && rm /tmp/{tid}.tgz && cd {w}"
    if base:
        fetch = f"git fetch -q /tmp/{tid}.tgz HEAD:refs/swarm/head && rm /tmp/{tid}.tgz" if tar is not None else "git fetch -q . refs/heads/cache:refs/swarm/head"
        unpack = f"cp -al {cache} {w}/.git && cd {w} && git config core.bare false && rm -f .git/FETCH_HEAD .git/index && {fetch}"
    elif s["kind"] == "bundles":
        m = bs["main_ref"]
        base_refs = " ".join(f"{r}:{r}" for r in bs["base_refs"]) or f"{m}:{m}"
        depth = "" if bs.get("review") else f"--depth={bs.get('depth', 50)} "
        unpack = f"cd {w} && git init -q -b swarm-snapshot . && git fetch -q {depth}/tmp/{tid}.tgz {base_refs} {m}:refs/swarm/head && rm /tmp/{tid}.tgz"
        if delta is not None:
            refs = " ".join(f"{r}:{r}" for r in bs["delta_refs"]); head_fetch = "+HEAD:refs/swarm/head " if bs.get("head_in_delta") else ""
            unpack += f" && git fetch -q /tmp/{tid}.delta {head_fetch}{refs} && rm /tmp/{tid}.delta"
        if s["head"] != bs["main_sha"] and not bs.get("head_in_delta"):
            unpack += f" && git update-ref refs/swarm/head {s['head']}"
        if bs["at_main"]: unpack += " && " + " && ".join(f"git update-ref {r} {s}" for r, s in bs["at_main"].items())
    clear = f"rm -rf {cache}; " if cache and not base else ""
    keep_repo = f" && {{ rm -rf {cache} && mkdir -p {cache.rsplit('/', 1)[0]} && cp -al .git {cache} && git -C {cache} config core.bare true && git -C {cache} update-ref refs/heads/cache {head} && git -C {cache} for-each-ref --format='delete %(refname)' | grep -vx 'delete refs/heads/cache' | git -C {cache} update-ref --stdin || rm -rf {cache}; }}" if cache and (big or base) else ""
    mf = getattr(b, "manifest_boot", None)
    boots = [mf(w), *(b.BOOTS[k] for k in getattr(b, "kinds", lambda c: [])(cmd))] if mf else []
    _t0 = time.time()
    rc, said = drs(did, f"S=no; U=none; {{ {clear}rm -rf {w} && mkdir {w} && {unpack} && {setup}{keep_repo} && git config user.email s@s && git config user.name s && git rev-parse HEAD > /tmp/{tid}.base && S=ok; }} 2>/tmp/{tid}.err; [ $S = ok ] || U=$(tail -c 300 /tmp/{tid}.err | tr '|\\n' '  '); " "if [ $S = ok ]; then export PATH=$HOME/.local/bin:$PATH; command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1; U=$(command -v uv || echo none); fi; "
        "if [ $S = ok ] && [ $U != none ]; then " + "".join(f"( {x} ); " for x in boots) + f"cd {w} && git add -A -- . ':(exclude)node_modules' ':(exclude).venv' ':(exclude)__pycache__' && git -c user.email=s@s -c user.name=s commit -qm boot; git rev-parse HEAD > /tmp/{tid}.base; fi; " f"echo \"<<<$S|$U|{'$(tail -c 3000 /tmp/manifest.log | base64 -w0)' if mf else ''}|$({HEADS})>>>\"", 500 + 1200 * bool(mf) + 900 * max(0, len(boots) - 1))
    got = said.strip().split("|")
    if got[0] != "ok": raise RuntimeError(f"snapshot setup failed in sandbox: {' '.join(' '.join(got[1:2]).split()) or f'rc={rc} ' + ' '.join(said.split())[-200:]}")
    if got[1:2] in ([], [""], ["none"]): raise RuntimeError("uv bootstrap failed in sandbox")
    installed = base64.b64decode(got[2]).decode(errors="replace")
    try:
        boot_heads = _heads(got[3])
        before = boot_heads[1] if lane_refs is not None else {}
        boot = boot_heads[2]
    except Exception: before, boot = None, ""
    b.last_boot = time.time() - _t0
    beat(did); step("boot")
    return dict(tid=tid, w=w, branch=branch, head=head, history=bool(history), before=before, installed=installed, base=boot or head)


def _collect_transcript(b, did, tid, w):
    """The box's opencode session export for this job, or None when the box no longer has it."""
    py = ("import os,sqlite3,sys; c=sqlite3.connect('file:'+os.path.expanduser('~/.local/share/opencode/opencode.db')+'?mode=ro',uri=True); "
          "r=c.execute('SELECT id FROM session WHERE directory=? OR directory=? ORDER BY time_created DESC LIMIT 1',(sys.argv[1],sys.argv[2])).fetchone(); print(r[0] if r else '')")
    path = f"/tmp/{tid}.session.json"
    cmd = (f"export PATH=$HOME/.opencode/bin:$HOME/.local/bin:$PATH; SID=$(python3 -c {shlex.quote(py)} {shlex.quote(w)} {shlex.quote('work/' + tid)} 2>/dev/null); "
           f"rm -f {path}; [ -n \"$SID\" ] && command -v opencode >/dev/null 2>&1 && opencode export \"$SID\" > {path} 2>/dev/null; "
           f"[ -s {path} ] && echo '<<<ok>>>' || echo '<<<>>>'")
    if b.drs(did, cmd, 120)[1].strip() != "ok": return None
    return b.get(did, path)


def _refs_copy(refs):
    """Plain mutable copy of the ref-readback dict one run filled."""
    if refs is None: return None
    return copy.deepcopy(refs)


def _run_box_job(b, did, st, job_id, tree_path, cmd, collect, timeout, branches=(), env=None, collect_patch=True, lane_refs=None,
                 before_run=None, attach=None, on_start=None, include_setup=True, reset_base=None, cleanup=True, routing_cfg=None, transcript=None):
    """Run one command in an already booted box repo and read back its log, patch, files and refs."""
    step = getattr(b, "step", lambda name: None)
    beat = getattr(b, "touch", None) or (lambda did: None)
    drs, get = b.drs, b.get
    tid, w, branch, head, history, before, installed = (st[k] for k in ("tid", "w", "branch", "head", "history", "before", "installed"))
    box_env = f"export PATH={w}/.venv/bin:$HOME/.local/bin:$PATH UV_CACHE_DIR=$HOME/.cache/uv-swarm UV_LINK_MODE=copy; "
    if routing_cfg is not None:
        cfg = base64.b64encode(routing_cfg).decode()
        route = f"/tmp/{tid}.routing"
        box_env += f"printf %s {shlex.quote(cfg)} | base64 -d > {route}; export SWARM_ROUTING={route}; "
    tail = f"$( {{ cat /tmp/{tid}.log; cat /tmp/{tid}.res; }} 2>/dev/null | tail -c 20000 | base64 -w0)"
    reset = ""
    if reset_base:
        reset = (f"git checkout -qf -B {shlex.quote(branch)} {shlex.quote(reset_base)} && git clean -fdxq -e .venv -e node_modules && "
                 f"echo {shlex.quote(reset_base)} > /tmp/{tid}.base")
    reset = (reset + " || { echo \"<<<1||>>>\"; exit 0; }; ") if reset else ""
    own_cmd = ""
    if lane_refs is not None and history:
        own_cmd = (f"cur=$(git symbolic-ref -q --short HEAD || true); if [ \"$cur\" = {shlex.quote(branch)} ]; then git add -A {EXCL}; git diff --cached --quiet || git -c user.email=s@s -c user.name=s commit -qm {shlex.quote('sandbox result of ' + job_id)}; base=$(cat /tmp/{tid}.base); "
                   f"if [ \"$(git rev-parse HEAD)\" != {shlex.quote(head)} ] && [ \"$base\" != {shlex.quote(head)} ]; then git branch -f swarm-own-tmp HEAD >/dev/null 2>&1 && git rebase --rebase-merges --onto {shlex.quote(head)} \"$base\" swarm-own-tmp >/dev/null 2>&1 && git diff --name-only {shlex.quote(head)} \"$base\" > /tmp/{tid}.setup && ! git diff --name-only {shlex.quote(branch)} HEAD | grep -qvxFf /tmp/{tid}.setup && "
                   f"git checkout -q -B {shlex.quote(branch)} HEAD && echo {shlex.quote(head)} > /tmp/{tid}.base && git branch -D swarm-own-tmp >/dev/null 2>&1 || {{ git rebase --abort >/dev/null 2>&1; git checkout -q -f {shlex.quote(branch)} >/dev/null 2>&1; git branch -D swarm-own-tmp >/dev/null 2>&1; }}; fi; fi; ")
    sampler = base64.b64encode(BOX_SAMPLER.encode()).decode()
    run_cmd = (f"cd {w} || {{ echo \"<<<1||>>>\"; exit 0; }}; {reset}T0=$(date +%s); {box_env}( {cmd} ) > /tmp/{tid}.log 2>&1 & P=$!; python3 -c \"$(echo {sampler} | base64 -d)\" $P $T0 > /tmp/{tid}.res 2>/dev/null & M=$!; wait $P; R=$?; wait $M; {own_cmd}echo \"<<<$R|{tail}|$({HEADS})>>>\"")
    if attach: out = b.bg_wait(did, attach["bg"], attach["end"])
    else:
        if before_run: before_run()
        beat(did); kw = {"env": env} if env else {}
        if on_start:
            kw["bg"] = f"/tmp/bg{time.time_ns()}"
            on_start(dict(bg=kw["bg"], end=time.time() + timeout, run=st))
        out = drs(did, run_cmd, timeout, **kw)
    rc, *more = out[1].strip().split("|")
    beat(did)
    if not rc.strip().isdigit():
        if not drs(did, f"echo \"<<<{tail}>>>\"", 60)[1].strip(): raise RuntimeError("box lost the run's output: the job, or a test it ran, cleaned /tmp or killed the run")
        rc, more = "125", []
    rc, heads = int(rc), None
    step("run")
    log = base64.b64decode(more[0] if more else drs(did, f"echo '<<<'{tail}'>>>'", 60)[1]).decode(errors="replace")
    try: heads = _heads(more[1])
    except Exception: pass
    if lane_refs is not None:
        try:
            if before is None: raise RuntimeError("refs before the run unread")
            at, carries = _bring_refs(b, did, w, tid, tree_path, branch, head, before, lane_refs, history, heads)
            if carries and not history: lane_refs["moved"].pop(at[11:], None)
            if not history and lane_refs.get("moved"): lane_refs.update(moved={}, error="snapshot without history, cannot bring back " + ", ".join(lane_refs["moved"]))
        except Exception as e:
            if lane_refs.get("seen") or any(x.startswith("lane/") and x != branch for x in branches):
                lane_refs["error"] = f"lane branches unread: {type(e).__name__}: {e}"[:200]
            else: lane_refs["warn"] = "box branches unread: any branch the brief did not name is lost"
    from_job = bool(lane_refs and lane_refs.get("from_job"))
    if collect_patch:
        own_tip = ((lane_refs or {}).get("own") or {}).get("tip")
        own_only = bool(own_tip and own_tip != (heads[2] if heads else ""))
        boot = (lane_refs or {}).get("boot")
        since = _safe_diff(tid, EXCL, shlex.quote(own_tip), tree=True, base_ref=shlex.quote(boot) if boot else None) if own_only else _safe_diff(tid, EXCL)
        if from_job:
            ref = shlex.quote(f"refs/heads/{branch}")
            safe_ref_diff = _safe_diff(tid, EXCL, ref)
            since = (f"git diff --cached --binary HEAD {EXCL} > /tmp/{tid}.wip && (export GIT_INDEX_FILE=/tmp/{tid}.idx; git read-tree {ref} || exit 1; if [ -s /tmp/{tid}.wip ] && ! git apply --cached --3way /tmp/{tid}.wip >/dev/null 2>&1; then git read-tree {ref}; {safe_ref_diff}; exit 1; fi; {safe_ref_diff})")
        out = drs(did, f"cd {w} && {{ rm -f .git/index.lock; git add -A && {since}; }} 2>/tmp/{tid}.err; st=$?; tar czf /tmp/{tid}.files.tgz {collect or '--files-from /dev/null'} 2>/dev/null; P=/tmp/{tid}.patch; F=/tmp/{tid}.files.tgz; if [ $(cat $P $F | wc -c) -le {INLINE if hasattr(b, 'release') else 12_000} ]; then echo \"<<<$st|$(base64 -w0 $P)|$(base64 -w0 $F)>>>\"; else echo \"<<<$st>>>\"; fi", 500)[1]
        out, *inline = out.strip().split("|")
        if out != "0" and not from_job:
            why = f"box work could not be read back (git exit {out[:20]}): " + " ".join(drs(did, f"echo \"<<<$(head -c 200 /tmp/{tid}.err)>>>\"", 60)[1].split())
            if rc != 124: raise RuntimeError(why)
            log, patch, files = f"{log}\n{why}\n", b"", b""   # out of time: the log is what is left of the run
        else:
            if from_job and out != "0": lane_refs.setdefault("error", "uncommitted box work did not apply to the job branch: not in the patch")
            patch, files = map(base64.b64decode, inline) if inline else (get(did, f"/tmp/{tid}.patch"), get(did, f"/tmp/{tid}.files.tgz"))
    else:
        patch, files = b"", b""
    if transcript is not None:
        try:
            raw = _collect_transcript(b, did, tid, w)
            if raw: pathlib.Path(transcript).write_text(secrets.scrub(raw.decode(errors="replace")))
        except Exception: pass
    if cleanup and not hasattr(b, "release"): drs(did, f"rm -rf {w} /tmp/{tid}.*; echo '<<<>>>'", 60)
    step("fetch")
    refs = _refs_copy(lane_refs)
    return rc, (f"[setup] {installed.strip()}\n" if include_setup and installed.strip() else "") + log, patch, files, refs


def run_job(did, tid, tree_path, cmd, collect, timeout, paths="", backend=None, branches=(), env=None, extra_paths=(), include_setup=True, history=None, collect_patch=True, lane_refs=None, snapshot=None, before_run=None, attach=None, on_start=None, routing_cfg=None, transcript=None):
    """Returns (exit code, log text, patch bytes, files tar bytes) for a job in a box; before_run runs once.
    on_start gets the run state just before a detached launch; attach (that state) collects this job without starting it again."""
    b = backend or devin
    step = getattr(b, "step", lambda name: None)
    beat = getattr(b, "touch", None) or (lambda did: None)
    beat(did)
    st = attach["run"] if attach else _boot(b, did, f"{tid}-{time.time_ns():x}", tree_path, cmd, paths, extra_paths, branches, history, snapshot, lane_refs, step, beat)
    rc, log, patch, files, _refs = _run_box_job(b, did, st, tid, tree_path, cmd, collect, timeout, branches=branches, env=env, collect_patch=collect_patch,
                                                lane_refs=lane_refs, before_run=before_run, attach=attach, on_start=on_start, include_setup=include_setup,
                                                routing_cfg=routing_cfg, transcript=transcript)
    return rc, log, patch, files


def _merge_group_refs(dst, src, skip):
    """Merge branch readback from one grouped run; the group's own per-brief branches come back as patches instead."""
    if dst is None or not src: return
    moved = {n: v for n, v in src.get("moved", {}).items() if n not in skip}
    if moved:
        dst.setdefault("moved", {}).update(moved); dst["seen"] = True
    unnamed = [n for n in src.get("unnamed", ()) if n not in skip]
    if unnamed:
        dst["unnamed"] = list(dict.fromkeys([*dst.get("unnamed", ()), *unnamed])); dst["seen"] = True
    if src.get("excl"): dst["excl"] = sorted(set(dst.get("excl", ())) | set(src["excl"]))
    if src.get("boot") and "boot" not in dst: dst["boot"] = src["boot"]
    for key in ("error", "warn"):
        if src.get(key) and key not in dst: dst[key] = src[key]


def run_group(did, tid, tree_path, jobs, timeout, paths="", backend=None, branches=(), env=None, extra_paths=(), include_setup=True, history=None,
              collect_patch=True, lane_refs=None, snapshot=None, before_run=None, routing_cfg=None, transcript=None):
    """Run same-project job dicts in sequence after one snapshot/boot; each dict carries id, cmd, branch and optional collect/timeout.
    Returns the first job's run_job tuple plus a per-job result list. Member branches are patch readbacks, not promoted refs."""
    if not jobs: raise ValueError("run_group needs at least one job")
    b = backend or devin
    step = getattr(b, "step", lambda name: None)
    beat = getattr(b, "touch", None) or (lambda did: None)
    drs = b.drs
    beat(did)
    boot_cmd = "\n".join(str(x.get("cmd") or "") for x in jobs)
    st = _boot(b, did, f"{tid}-{time.time_ns():x}", tree_path, boot_cmd, paths, extra_paths, branches, history, snapshot, lane_refs, step, beat)
    results, skip = [], {str(x.get("branch") or st["branch"]) for x in jobs}
    try:
        for i, spec in enumerate(jobs):
            one_refs = {} if lane_refs is not None else None
            branch = str(spec.get("branch") or st["branch"])
            run_st = dict(st, tid=f"{st['tid']}-{i}", branch=branch)
            rc, log, patch, files, refs = _run_box_job(b, did, run_st, str(spec.get("id") or tid), tree_path, spec["cmd"], spec.get("collect", ""),
                                                        int(spec.get("timeout") or timeout), branches=branches, env=env, collect_patch=collect_patch,
                                                        lane_refs=one_refs, before_run=before_run if i == 0 else None,
                                                        include_setup=include_setup and i == 0, reset_base=st.get("base") or st["head"], cleanup=False,
                                                        routing_cfg=routing_cfg, transcript=transcript if i == 0 else None)
            _merge_group_refs(lane_refs, refs, skip)
            results.append({"id": str(spec.get("id") or tid), "branch": branch, "rc": rc, "log": log, "patch": patch, "files": files, "refs": refs})
    finally:
        if not hasattr(b, "release"): drs(did, f"rm -rf {st['w']} /tmp/{st['tid']}.* /tmp/{st['tid']}-*; echo '<<<>>>'", 60)
    first = results[0]
    return first["rc"], first["log"], first["patch"], first["files"], results
