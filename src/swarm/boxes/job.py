"""Run a box job: snapshot/bundle a worktree, run the job, and bring branches, patch and files back."""
from __future__ import annotations
import logging

import base64, copy, fcntl, hashlib, io, os, pathlib, re, shlex, shutil, subprocess, sys, tarfile, tempfile, time

from swarm.core.config import git_process as _git
from swarm.core import secrets, settings
from swarm.core.landing import restack as rebase
from swarm.core.contexts import BoxContext
from . import devin
from .agent37 import UV_CACHE_DIR, repo_key
from .shared import stage_shared_inputs, project_shared_inputs, _project_top, _restore_shared_cmd


EXCL = "-- . ':(exclude)*.egg-info' ':(exclude)node_modules' ':(exclude).venv' ':(exclude)__pycache__' ':(exclude)*.pyc' ':(exclude).pytest_cache' ':(exclude).hyperframes'"
SNAP_CACHE, SNAP_LOCKS = None, pathlib.Path("/var/tmp")
def snap_cache():
    """Where git bundles are kept between jobs: sandbox.cache_dir, else the user's cache directory."""
    return SNAP_CACHE or settings.path("sandbox.cache_dir") or pathlib.Path(os.environ.get("XDG_CACHE_HOME") or pathlib.Path.home() / ".cache") / "swarm-snap-cache"
TMP = "/tmp"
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


def _lock_file(path):
    """Open a shared lock file for flock; another user's 0644 file is opened read-only (flock needs no write)."""
    try: return open(path, "a")
    except PermissionError: return open(path, "r")


def _snap_slot(load_stop, other_running):
    """One of two snapshot slots; a loaded host delays a snapshot by at most SNAP_LOAD_WAIT_S (a box run takes load off)."""
    start = time.monotonic(); deadline = start + 600
    while True:
        while load_stop is not None and os.getloadavg()[0] > load_stop and other_running and other_running():
            if time.monotonic() >= start + SNAP_LOAD_WAIT_S: break
            time.sleep(1)
        for n in range(2):
            f = _lock_file(SNAP_LOCKS / f".swarm-snap-{n}.lock")
            try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: f.close(); continue
            return f
        if time.monotonic() >= deadline: raise RuntimeError("snapshot wait exceeded 600s")
        time.sleep(.2)


def _listed(path):
    """ref -> sha for the refs a bundle actually carries (a ref whose tip is already in the prerequisite is not listed)."""
    out = subprocess.run(["git", "bundle", "list-heads", str(path)], capture_output=True, text=True, check=True).stdout
    return {ref: sha for sha, ref in (line.split() for line in out.splitlines())}


def _base(tree, key, want, base):
    """Link the repo's cached bundle to base; returns the cached file and the main refs in it (ref -> sha). One bundle per repo, kept while main still holds its tips: packing a big repo takes half a minute of CPU."""
    tips = [_git(tree, "rev-parse", r, text=True, check=True).stdout.strip() for r in want]
    def usable(p): return not _git(tree, "bundle", "verify", str(p)).returncode and set(old := _listed(p)) == set(want) and not any(_git(tree, "merge-base", "--is-ancestor", s, r).returncode for r, s in old.items())
    cache = snap_cache()
    with _lock_file(cache / f"{key}.lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)   # two jobs of one repo build it once
        cached = next((p for p in cache.glob(f"{key}-*.bundle") if usable(p)), None)
        if not cached:
            cached, tmp = cache / f"{key}-{'-'.join(tips)}.bundle", cache / f".{key}.tmp"
            subprocess.run(["git", "-c", "pack.threads=2", "-C", str(tree), "bundle", "create", "-q", str(tmp), *want], capture_output=True, check=True)
            os.replace(tmp, cached)
        cached.touch()
        for p in cache.iterdir():
            if p.suffix in (".bundle", ".tmp") and p != cached and (p.name.startswith(f"{key}-") or time.time() - p.stat().st_mtime > 3 * 86400): p.unlink(missing_ok=True)
        try: os.link(cached, base)
        except OSError: shutil.copyfile(cached, base)
    return cached, _listed(base)


def _bundles(tree, snap, branches):
    g = lambda *a: _git(tree, *a, text=True, check=True).stdout.strip()
    want = [r for r in ("refs/heads/main", "refs/heads/master") if _has(tree, r)]
    if not want: raise RuntimeError("no main branch")
    main_ref = want[0]; main = g("rev-parse", main_ref); common = g("rev-parse", "--path-format=absolute", "--git-common-dir")
    key = hashlib.sha1(common.encode()).hexdigest()[:16]
    snap_cache().mkdir(parents=True, exist_ok=True)
    base = snap / "base.bundle"; cached, old = _base(tree, key, want, base)
    full = lambda b: b if b.startswith("refs/") and _has(tree, b) else next((r for r in (f"refs/heads/{b}", f"refs/tags/{b}", f"refs/remotes/{b}") if _has(tree, r)), "")
    named = {b: full(b) for b in dict.fromkeys(branches) if b not in ("main", "master")}
    refs = ["HEAD", *(r for r in want if g("rev-parse", r) != old[r]), *dict.fromkeys(r for r in named.values() if r and r not in want)]
    def in_main(sha): return _git(tree, "merge-base", "--is-ancestor", sha, main).returncode == 0
    merged = {r: s for r in refs[1:] if r not in want and (s := g("rev-parse", r)) != main and in_main(s)}   # already merged: main's history carries it, a ref update is enough
    refs = [r for r in refs if r not in merged]
    tmp = []
    try:
        for i, (t, r) in enumerate(named.items()):
            if r: continue
            sha = _git(tree, "rev-parse", "--verify", "-q", f"{t}^{{commit}}", text=True).stdout.strip()
            if not sha: continue
            ref = f"refs/swarm-review/{os.getpid()}-{time.time_ns()}-{i}-{sha[:12]}"
            if _git(tree, "update-ref", ref, sha).returncode == 0: tmp.append(ref); refs.append(ref)
        tips = {r: g("rev-parse", r) for r in refs}
        depth = 50
        edge = [l[1:] for l in g("rev-list", "--boundary", main, *(f"^{o}" for o in old.values())).splitlines() if l[0] == "-"]   # what main's newer commits build on
        for sha in [*tips.values(), *merged.values(), *([g("merge-base", "--octopus", *edge)] if edge else [])]:
            if sha == main or _git(tree, "merge-base", "--is-ancestor", main, sha).returncode == 0: continue   # at or ahead of main: main's tip is enough
            base_sha = sha if in_main(sha) else _git(tree, "merge-base", main, sha, text=True).stdout.strip()
            if not base_sha: raise RuntimeError("branch shares no history with main")
            depth = max(depth, int(g("rev-list", "--count", f"{base_sha}..{main}")) + 1)
        delta = snap / "delta.bundle" if any(sha not in old.values() for sha in tips.values()) else None
        if delta:
            made = _git(tree, "bundle", "create", "-q", str(delta), *refs, *(f"^{o}" for o in old.values()))
            if made.returncode and b"empty bundle" in made.stderr: delta, delta_refs = None, []   # every ref sits at or below main
            else: made.check_returncode(); listed = _listed(delta); delta_refs = [r for r in refs if r in listed]
            if delta and main not in old.values() and delta.stat().st_size > base.stat().st_size / 4: cached.unlink(missing_ok=True)   # the next job starts a fresh base
        else: delta_refs = []
        at_main = [r for r in refs if r not in delta_refs]
        for r in at_main:
            if tips[r] != main and not in_main(tips[r]): raise RuntimeError("named branch is neither in the delta nor at main")   # an old tip is in main's history
    finally:
        for r in tmp: _git(tree, "update-ref", "-d", r)
    return dict(base=base, delta=delta, main_ref=main_ref, main_sha=main, base_refs=list(old), delta_refs=[r for r in delta_refs if r != "HEAD"], head_in_delta="HEAD" in delta_refs, depth=depth, at_main={**{r: tips[r] for r in at_main if r != "HEAD"}, **merged}, review=bool(tmp or merged))   # review: an old tip needs full history


_REV = re.compile(r"commits\s+([\w./-]+)\.\.([\w./-]+)")
_REF = re.compile(r"refs/heads/[A-Za-z0-9_-]+(?:[./][A-Za-z0-9_-]+)*")


def review_revs(text):
    """Commit endpoints a review brief names ('commits BASE..TIP'): both sides, unique, in order, HEAD skip."""
    return list(dict.fromkeys(r for a, b in _REV.findall(text or "") for r in (a.strip("."), b.strip(".")) if r and r != "HEAD"))


HEADS = "{ git symbolic-ref -q HEAD || echo -; git rev-parse HEAD; git for-each-ref --format='%(objectname) %(refname)' refs/heads; } | base64 -w0"
INLINE = 65_000   # bytes of patch + files that come back in the call that makes them


def _heads(b64):
    """(HEAD ref or "-", {ref: sha} of the box repo's branches, HEAD sha) from the output of HEADS."""
    lines = base64.b64decode(b64).decode(errors="replace").splitlines()
    return lines[0], {n: s for s, n in (l.split(" ", 1) for l in lines[2:]) if re.fullmatch("[0-9a-f]{40}", s)}, lines[1].strip()


def _bring_refs(b, did, w, tid, tree_path, branch, head, before, got, history, heads=None, ignore=()):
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
    own_tip = own or (sha if own_head else None)
    moved = {n: (before.get(n), s) for n, s in after.items() if n.startswith("refs/heads/lane/") and s != before.get(n) and not (n == mine and at == mine) and not (n not in before and (s in before.values() or has(s)))}   # a new name on an old commit is no work
    if history:
        # Preserve new side branches without offering them for promotion.
        for n, s in after.items():
            if n == mine or n.startswith("refs/heads/lane/") or n in before or n[11:] in ignore: continue
            # A fresh-box retry can recreate a commit already parked on the host.
            if s != own_tip and s not in before.values() and _git(tree_path, "merge-base", "--is-ancestor", s, head).returncode:
                moved[n] = (None, s)
    got["unnamed"] = [n[11:] for n in moved if n.startswith("refs/heads/lane/") and not _REF.fullmatch(n)]
    got["seen"] = bool(moved)
    moved = {n: v for n, v in moved.items() if not n.startswith("refs/heads/lane/") or _REF.fullmatch(n)}
    tip, carries = after.get(at), False
    idle = at != mine and at not in before and bool(tip) and (tip in before.values() or has(tip))
    if not idle and at != mine and at not in before and at in after:
        carries = b.drs(did, f"cd {w} && git merge-base --is-ancestor $(git rev-parse -q --verify {shlex.quote(mine)} || cat {TMP}/{tid}.base) HEAD; echo '<<<'$?'>>>'", 60)[1].strip() == "0"
        if carries: moved.pop(mine, None)
    lane_tips = {v[1] for n, v in moved.items() if n.startswith("refs/heads/lane/")}
    from_job = bool(history and not own_head and at != mine and mine in after and not carries and (sha in before.values() or sha == after[mine] or sha in lane_tips or has(sha)))
    if from_job: moved.pop(mine, None)
    got["moved"], got["from_job"] = {n[11:]: v for n, v in moved.items()}, from_job
    if own_tip:
        got["own"] = {"tip": own_tip}
        try:
            raw = b.drs(did, f"cd {w} && echo '<<<'$(git log -1 --format=%B {shlex.quote(own_tip)} | base64 -w0)'>>>'", 60)[1].strip()
            if raw: got["own"]["message"] = base64.b64decode(raw).decode(errors="replace").rstrip("\n")
        except Exception as exc: logging.getLogger(__name__).debug("box own tip message read failed: %s", type(exc).__name__)
    if not moved and not own_tip: return at, carries
    if before.get(mine, head) != head: got["boot"] = before[mine]
    got["excl"] = sorted({head, *(s for s in before.values() if has(s))})
    f = f"{TMP}/{tid}.bundle"
    extra = (["HEAD"] if at == "-" else [at]) if own_head else []
    refs = list(dict.fromkeys([*moved, *([mine] if own else []), *extra]))
    excludes = shlex.join(got["excl"])
    size = devin.size_reply(b.drs, did, f"cd {w} && rm -f {f}; E=; for s in {excludes}; do git cat-file -e \"$s^{{commit}}\" 2>/dev/null && E=\"$E ^$s\"; done; git bundle create -q {f} {shlex.join(refs)} $E >/dev/null 2>&1 || git bundle create -q {f} {shlex.join(refs)} >/dev/null 2>&1; echo '<<<'$(cat {f} 2>/dev/null | wc -c)'>>>'", 300, f"bundle creation {f}")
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
        if own_ok:
            g("update-ref", own_ref, own_tip)
            if not (got.get("own") or {}).get("message"):
                got.setdefault("own", {})["tip"] = own_tip
                got["own"]["message"] = out("log", "-1", "--format=%B", own_tip).rstrip("\n")
    for name, new in have.items():
        boot = got.get("boot") and g("merge-base", "--is-ancestor", got["boot"], new).returncode == 0
        if g("update-ref", _parked(jid, name), new).returncode: lost.append(f"{name} {new[:12]} could not be stored"); continue
        done.append(f"{name}@{new[:12]}" + (" (holds the box setup commit)" if boot else ""))
        if not boot and name.startswith("lane/"): moves[name] = (moved[name][0], new)
    return done, lost, moves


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


def _cache_env(cache):
    """Shell exports keeping python, pytest, ruff, mypy and npm caches in one per-repo box cache dir."""
    if not cache: return ""
    q = lambda name: shlex.quote(f"{cache}/{name}")
    d = " ".join(q(n) for n in ("pycache", "pytest", "ruff", "mypy", "npm"))
    return (f"mkdir -p {d}; export PYTHONPYCACHEPREFIX={q('pycache')} "
            f"RUFF_CACHE_DIR={q('ruff')} MYPY_CACHE_DIR={q('mypy')} npm_config_cache={q('npm')} "
            f"PYTEST_ADDOPTS=\"${{PYTEST_ADDOPTS:+$PYTEST_ADDOPTS }}-o cache_dir={cache}/pytest\"; ")


def _branch_bundle(tree, snap, branches):
    """Archive snapshots have no .git. Carry named local branches separately."""
    names = dict.fromkeys(b.removeprefix("refs/heads/") for b in branches)
    refs = [f"refs/heads/{b}" for b in names if _has(tree, f"refs/heads/{b}")]
    if not refs: return None
    path = pathlib.Path(snap) / "branches.bundle"
    _git(tree, "-c", "pack.threads=2", "bundle", "create", "-q", str(path), *refs, check=True)
    return path, refs


def _snap_gzip_state(tree_path):
    """Small per-repo state file in the snapshot cache: the last snapshot's compressed and uncompressed bytes."""
    top = _project_top(tree_path)
    key = f"{pathlib.Path(top).name}-{hashlib.sha1(top.encode()).hexdigest()[:10]}"
    d = snap_cache() / ".snap-gzip"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{key}.txt"


def snap_gzip_level(tree_path):
    """Box snapshot gzip level: 1 everywhere, 0 only for a repo whose last snapshot shrank under 5%; unknown repo: 1."""
    try:
        c, u = _snap_gzip_state(tree_path).read_text().split()[:2]
        return 0 if int(c) / max(int(u), 1) > 0.95 else 1
    except Exception:
        return 1


def _remember_gzip(tree_path, payload):
    """Remember this snapshot's compression ratio for the repo's next snapshot."""
    try:
        if isinstance(payload, (bytes, bytearray)):
            c, tail = len(payload), payload[-4:]
        else:
            c = pathlib.Path(payload).stat().st_size
            with open(payload, "rb") as f:
                f.seek(-4, 2); tail = f.read(4)
        u = int.from_bytes(tail, "little")
        _snap_gzip_state(tree_path).write_text(f"{c} {max(u, 1)}\n")
    except (OSError, ValueError, TypeError): pass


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
                try:
                    subprocess.run(["git", "init", "-q", "-b", "swarm-snapshot", str(repo)], capture_output=True, check=True)
                except subprocess.CalledProcessError as e:
                    print(f"box snapshot: git init failed: {secrets.scrub((e.stderr or b'').decode(errors='replace')[-400:])}", file=sys.stderr, flush=True); raise
                uri = pathlib.Path(tree_path).resolve().as_uri()
                pull = ["git", "-C", str(repo), "fetch", "-q", "--upload-pack", "git -c pack.threads=2 upload-pack", "--no-tags", uri]
                try:
                    subprocess.run([*pull, "HEAD:refs/swarm/head"], capture_output=True, check=True)
                except subprocess.CalledProcessError as e:
                    print(f"box snapshot: fetch HEAD failed: {secrets.scrub((e.stderr or b'').decode(errors='replace')[-400:])}", file=sys.stderr, flush=True); raise
                refs = [f"refs/heads/{x}:refs/heads/{x}" for x in dict.fromkeys(("main", "master", *branches)) if _has(tree_path, f"refs/heads/{x}")]
                if refs:
                    try:
                        subprocess.run([*pull, *refs], capture_output=True, check=True)
                    except subprocess.CalledProcessError as e:
                        print(f"box snapshot: fetch refs failed: {secrets.scrub((e.stderr or b'').decode(errors='replace')[-400:])}", file=sys.stderr, flush=True); raise
                try:
                    subprocess.run(["tar", "cf", str(tar), "-C", str(repo), ".git"], capture_output=True, check=True)
                except subprocess.CalledProcessError as e:
                    print(f"box snapshot: tar failed: {secrets.scrub((e.stderr or b'').decode(errors='replace')[-400:])}", file=sys.stderr, flush=True); raise
                big = tar.stat().st_size > getattr(b, "CACHE_MIN", 0); kind = "full"
        elif cap is None:
            tar = pathlib.Path(snap.name) / "snap.tgz"
            lvl = snap_gzip_level(tree_path)
            subprocess.run(["git", "-C", tree_path, "archive", "--format=tar.gz", f"-{lvl}", "-o", str(tar), "HEAD", *(["--", *have] if have else [])], capture_output=True, check=True)
            _remember_gzip(tree_path, tar)
        else:
            lvl = snap_gzip_level(tree_path)
            tar = _git(tree_path, "archive", "--format=tar.gz", f"-{lvl}", "HEAD", *(["--", *have] if have else []), check=True).stdout
            _remember_gzip(tree_path, tar)
        bb = _branch_bundle(tree_path, snap.name, branches) if branches and not history else None
    finally:
        if slot: slot.close()
    return dict(snap=snap, tar=tar, bundles=bs, history=history, head=head, have=have, big=big, kind=kind, cap=cap, branches_bundle=bb)


def _safe_diff(tid, only, ref="HEAD", tree=False, base_ref=None):
    """Patch from base to HEAD (or ref): merge-tree when the work does not descend from base instead of reverting newer main."""
    trunk = ('tr=$(git rev-parse -q --verify main 2>/dev/null || git rev-parse -q --verify master 2>/dev/null); '
             'cur=$(git symbolic-ref -q --short HEAD 2>/dev/null || true); '
             f'[ -n "$tr" ] && [ "$cur" != main ] && [ "$cur" != master ] && [ "$(git rev-parse -q --verify {ref} 2>/dev/null)" != "$tr" ] && git merge-base --is-ancestor "$tr" {ref} 2>/dev/null')
    mt = f'git merge-tree --write-tree \"$base\" \"$box\" > {TMP}/{tid}.mt 2>&1'
    if tree:
        pick = f"git merge-base --is-ancestor {base_ref} {ref} 2>/dev/null && base={base_ref}; " if base_ref else ""
        return (f"base=$(cat {TMP}/{tid}.base); {pick}if git merge-base --is-ancestor \"$base\" {ref} 2>/dev/null; then git diff --binary \"$base\" {ref} {only} > {TMP}/{tid}.patch; "
                f"elif {trunk}; then git diff --binary \"$base\" {ref} {only} > {TMP}/{tid}.patch; "
                f"else box=$(git commit-tree \"$(git rev-parse {ref}^{{tree}})\" -p {ref} -m wip) && if {mt}; then t=$(head -n1 {TMP}/{tid}.mt) && git diff --binary \"$base\" \"$t\" {only} > {TMP}/{tid}.patch; else cat {TMP}/{tid}.mt >&2; false; fi; fi")
    return (f"base=$(cat {TMP}/{tid}.base); if git merge-base --is-ancestor \"$base\" {ref} 2>/dev/null; then git diff --cached --binary \"$base\" {only} > {TMP}/{tid}.patch; "
            f"elif {trunk}; then git diff --cached --binary \"$base\" {only} > {TMP}/{tid}.patch; "
            f"else box=$(git commit-tree \"$(git write-tree)\" -p {ref} -m wip) && if {mt}; then t=$(head -n1 {TMP}/{tid}.mt) && git diff --binary \"$base\" \"$t\" {only} > {TMP}/{tid}.patch; else cat {TMP}/{tid}.mt >&2; false; fi; fi")


def _boot(b, did, tid, tree_path, cmd, paths, extra_paths, branches, history, snapshot, lane_refs, step, beat):
    """Snapshot, upload and set up the box repo of one job; returns what its run and collection need, all of it plain JSON."""
    drs, put = b.drs, b.put
    s = snapshot or prepare(tree_path, b, paths, extra_paths, branches, history)
    snap, tar, history, head, have, big, cap, bs = (s[k] for k in ("snap", "tar", "history", "head", "have", "big", "cap", "bundles"))
    delta = bs["delta"] if bs else None
    bb = s.get("branches_bundle")
    cache = None if bs and bs.get("review") else getattr(b, "CACHE", None) if history else None
    cache_env = f"{cache}/env/{repo_key(tree_path)}" if cache else ""
    base = ""
    if cache:
        cache = f"{cache}/{repo_key(tree_path)}"
        base = drs(did, f'b=$(git -C {shlex.quote(cache)} rev-parse -q --verify refs/heads/cache 2>/dev/null); s=$(git -C {shlex.quote(cache)} rev-parse --is-shallow-repository 2>/dev/null); [ -n "$b" ] && [ "$s" = false ] && echo "<<<$b>>>" || echo "<<<>>>"', 60)[1].strip()
        if not (re.fullmatch("[0-9a-f]{40}", base) and _git(tree_path, "merge-base", "--is-ancestor", base, "HEAD").returncode == 0): base = ""
        if base and any(_has(tree_path, f"refs/heads/{n}") for n in branches): base = ""
        if base and s["kind"] == "archive": base = ""
        if base:
            tar, delta = None, None
            if base != head:
                tar = pathlib.Path(snap.name) / "since.bundle"
                _git(tree_path, "bundle", "create", "-q", str(tar), "HEAD", f"^{base}", check=True)
    if bb and cap is not None:
        cap -= bb[0].stat().st_size
        if cap <= 0: raise RuntimeError(f"branch bundle over {s['cap']} bytes")
    for lim in (1_000_000, 200_000, 50_000) if cap is not None else ():
        if len(tar) <= cap: break
        ls = _git(tree_path, "ls-tree", "-r", "-l", "-z", "HEAD", *(["--", *have] if have else []), check=True).stdout.decode(errors="replace")
        keepf = [e.split("\t", 1)[1] for e in ls.split("\0") if "\t" in e and e.split("\t", 1)[0].split()[-1].isdigit() and int(e.split("\t", 1)[0].split()[-1]) <= lim]
        tar = subprocess.run(["git", "-C", tree_path, "archive", "--format=tar.gz", f"-{snap_gzip_level(tree_path)}", "HEAD", "--", *keepf], capture_output=True, check=True, env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"}).stdout
    if cap is not None and len(tar) > cap: raise RuntimeError(f"snapshot {len(tar)} bytes over {cap}")
    w = f"{TMP}/job-{tid}"
    step("snapshot")
    bb_inline = ""
    with snap:
        if tar is not None and not put(did, f"{TMP}/{tid}.tgz", tar): raise RuntimeError("upload size mismatch")
        if delta is not None and not put(did, f"{TMP}/{tid}.delta", delta): raise RuntimeError("upload size mismatch")
        if bb is not None:
            bbb = bb[0].read_bytes() if isinstance(bb[0], pathlib.Path) else bytes(bb[0])
            if hasattr(b, "release") and cap is None and len(bbb) <= 45_000:
                b64b = base64.b64encode(bbb).decode()
                bb_inline = f"echo {b64b} | base64 -d > {TMP}/{tid}.branches && [ \"$(wc -c < {TMP}/{tid}.branches)\" = {len(bbb)} ] || {{ echo '<<<97||>>>'; exit 0; }}; "
            elif not put(did, f"{TMP}/{tid}.branches", bb[0] if cap is None else bbb): raise RuntimeError("branch bundle upload size mismatch")
    beat(did); step("upload")
    branch = _git(tree_path, "symbolic-ref", "-q", "--short", "HEAD", text=True).stdout.strip() or "swarm"
    if history:
        setup = f"git checkout -qf -B {shlex.quote(branch)} refs/swarm/head"
    else:
        # Keep the synthetic archive commit off the incoming main/master branch.
        init = "git init -q -b swarm-snapshot" if bb else "git init -q"
        setup = init + " && git add -A -f && git -c user.email=s@s -c user.name=s commit -qm base"
    unpack = f"tar xf {TMP}/{tid}.tgz --no-same-owner -C {w} && rm {TMP}/{tid}.tgz && cd {w}"
    if base:
        fetch = f"git fetch -q {TMP}/{tid}.tgz HEAD:refs/swarm/head && rm {TMP}/{tid}.tgz" if tar is not None else "git fetch -q . refs/heads/cache:refs/swarm/head"
        unpack = f"cp -al {shlex.quote(cache)} {w}/.git && cd {w} && git config core.bare false && rm -f .git/FETCH_HEAD .git/index && {fetch}"
    elif s["kind"] == "bundles":
        m = shlex.quote(f"{bs['main_ref']}:refs/swarm/head")
        base_refs = " ".join(shlex.quote(f"{r}:{r}") for r in bs["base_refs"]) or shlex.quote(f"{bs['main_ref']}:{bs['main_ref']}")
        depth = "" if bs.get("review") else f"--depth={bs.get('depth', 50)} "
        unpack = f"cd {w} && git init -q -b swarm-snapshot . && git fetch -q {depth}{TMP}/{tid}.tgz {base_refs} {m} && rm {TMP}/{tid}.tgz"
        if delta is not None:
            refs = " ".join(shlex.quote(f"{r}:{r}") for r in bs["delta_refs"]); head_fetch = "+HEAD:refs/swarm/head " if bs.get("head_in_delta") else ""
            unpack += f" && git fetch -q {TMP}/{tid}.delta {head_fetch}{refs} && rm {TMP}/{tid}.delta"
        if not bs.get("head_in_delta"):
            unpack += f" && git update-ref refs/swarm/head {shlex.quote(str(s['head']))}"
        if bs["at_main"]: unpack += " && " + " && ".join(f"git update-ref {shlex.quote(str(r))} {shlex.quote(str(s))}" for r, s in bs["at_main"].items())
    clear = f"rm -rf {shlex.quote(cache)}; " if cache and not base else ""
    qc, qh = shlex.quote(cache), shlex.quote(str(head))
    if bb:
        refs = " ".join(shlex.quote(f"{r}:{r}") for r in bb[1])
        setup += f" && git fetch -q {TMP}/{tid}.branches {refs} && rm {TMP}/{tid}.branches"
    keep_repo = f" && {{ rm -rf {qc} && mkdir -p {shlex.quote(cache.rsplit('/', 1)[0])} && cp -al .git {qc} && git -C {qc} config core.bare true && git -C {qc} update-ref refs/heads/cache {qh} && git -C {qc} for-each-ref --format='delete %(refname)' | grep -vx 'delete refs/heads/cache' | git -C {qc} update-ref --stdin || rm -rf {qc}; }}" if cache and (big or base) else ""
    mf = getattr(b, "manifest_boot", None)
    boots = [mf(w), *(b.BOOTS[k] for k in getattr(b, "kinds", lambda c: [])(cmd))] if mf else []
    _t0 = time.time()
    rc, said = drs(did, f"S=no; U=none; {{ {bb_inline}{clear}rm -rf {w} && mkdir {w} && {unpack} && {setup}{keep_repo} && git config user.email s@s && git config user.name s && git rev-parse HEAD > {TMP}/{tid}.base && S=ok; }} 2>{TMP}/{tid}.err; [ $S = ok ] || U=$(tail -c 300 {TMP}/{tid}.err | tr '|\\n' '  '); " "if [ $S = ok ]; then export PATH=$HOME/.local/bin:$PATH; command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1; U=$(command -v uv || echo none); fi; "
        "if [ $S = ok ] && [ $U != none ]; then " + _cache_env(cache_env) + "".join(f"( {x} ); " for x in boots) + f"cd {w} && git add -A -- . ':(exclude)node_modules' ':(exclude).venv' ':(exclude)__pycache__' && git -c user.email=s@s -c user.name=s commit -qm boot; git rev-parse HEAD > {TMP}/{tid}.base; fi; " f"echo \"<<<$S|$U|{'$(tail -c 3000 {TMP}/manifest.log | base64 -w0)' if mf else ''}|$({HEADS})>>>\"", 500 + 1200 * bool(mf) + 900 * max(0, len(boots) - 1))
    got = said.strip().split("|")
    if got[0] != "ok":
        tail = ' '.join(said.split())[-200:]; none = f"no <<<>>> marker in box reply (rc={rc}, " + (f"box said: {tail})" if tail else "empty output)") if len(got) < 2 else f"box reported {got[0]!r} with no error text (rc={rc})" + (f": {tail}" if tail else ""); raise RuntimeError(f"snapshot setup failed in sandbox: {' '.join(' '.join(got[1:2]).split()) or none}")
    if got[1:2] in ([], [""], ["none"]): raise RuntimeError("uv bootstrap failed in sandbox")
    installed = base64.b64decode(got[2]).decode(errors="replace")
    try:
        boot_heads = _heads(got[3])
        before = boot_heads[1] if lane_refs is not None else {}
        boot = boot_heads[2]
    except Exception: before, boot = None, ""
    b.last_boot = time.time() - _t0
    beat(did); step("boot")
    return dict(tid=tid, w=w, branch=branch, head=head, history=bool(history), before=before, installed=installed, base=boot or head, cache_env=cache_env)


def _collect_transcript(b, did, tid, w):
    """The box's opencode session export for this job, or None when the box no longer has it."""
    py = ("import os,sqlite3,sys; c=sqlite3.connect('file:'+os.path.expanduser('~/.local/share/opencode/opencode.db')+'?mode=ro',uri=True); "
          "r=c.execute('SELECT id FROM session WHERE directory=? OR directory=? ORDER BY time_created DESC LIMIT 1',(sys.argv[1],sys.argv[2])).fetchone(); print(r[0] if r else '')")
    path = f"{TMP}/{tid}.session.json"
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
                  before_run=None, attach=None, on_start=None, include_setup=True, reset_base=None, cleanup=True, routing_cfg=None, transcript=None, key_b64=None):
    """Run one command in an already booted box repo and read back its log, patch, files and refs."""
    step = getattr(b, "step", lambda name: None)
    beat = getattr(b, "touch", None) or (lambda did: None)
    drs, get = b.drs, b.get
    tid, w, branch, head, history, before, installed = (st[k] for k in ("tid", "w", "branch", "head", "history", "before", "installed"))
    box_env = f"export PATH={w}/.venv/bin:$HOME/.local/bin:$PATH UV_CACHE_DIR={UV_CACHE_DIR}; unset UV_LINK_MODE; " + _cache_env(st.get("cache_env", ""))
    if routing_cfg is not None: route = f"{TMP}/{tid}.routing"; box_env += f"export SWARM_ROUTING={route}; "
    tail = f"$( {{ cat {TMP}/{tid}.log; cat {TMP}/{tid}.res; }} 2>/dev/null | tail -c 20000 | base64 -w0)"
    reset = ""
    if reset_base:
        reset = (f"git checkout -qf -B {shlex.quote(branch)} {shlex.quote(reset_base)} && git clean -fdxq -e .venv -e node_modules && "
                 f"echo {shlex.quote(reset_base)} > {TMP}/{tid}.base")
    reset = (reset + " || { echo \"<<<1||>>>\"; exit 0; }; ") if reset else ""
    own_cmd = ""
    if lane_refs is not None and history:
        own_cmd = (f"cur=$(git symbolic-ref -q --short HEAD || true); if [ \"$cur\" = {shlex.quote(branch)} ]; then git add -A {EXCL}; git diff --cached --quiet || git -c user.email=s@s -c user.name=s commit -qm {shlex.quote('sandbox result of ' + job_id)}; base=$(cat {TMP}/{tid}.base); "
                   f"if [ \"$(git rev-parse HEAD)\" != {shlex.quote(head)} ] && [ \"$base\" != {shlex.quote(head)} ]; then git branch -f swarm-own-tmp HEAD >/dev/null 2>&1 && git rebase --rebase-merges --onto {shlex.quote(head)} \"$base\" swarm-own-tmp >/dev/null 2>&1 && git diff --name-only {shlex.quote(head)} \"$base\" > {TMP}/{tid}.setup && ! git diff --name-only {shlex.quote(branch)} HEAD | grep -qvxFf {TMP}/{tid}.setup && "
                   f"git checkout -q -B {shlex.quote(branch)} HEAD && echo {shlex.quote(head)} > {TMP}/{tid}.base && git branch -D swarm-own-tmp >/dev/null 2>&1 || {{ git rebase --abort >/dev/null 2>&1; git checkout -q -f {shlex.quote(branch)} >/dev/null 2>&1; git branch -D swarm-own-tmp >/dev/null 2>&1; }}; fi; "
                   f"elif [ -n \"$cur\" ] && [ \"${{cur#lane/}}\" != \"$cur\" ]; then git add -A {EXCL}; git diff --cached --quiet || git -c user.email=s@s -c user.name=s commit -qm {shlex.quote('sandbox result of ' + job_id)}; fi; ")
    sampler = base64.b64encode(BOX_SAMPLER.encode()).decode()
    route_b64 = base64.b64encode(routing_cfg).decode() if routing_cfg is not None else ""
    keyfile = getattr(b, "KEY_FILE", "/tmp/oc-key") if key_b64 else ""
    clear_results = " ".join(f"{TMP}/{tid}.{x}" for x in ("patch", "files.tgz", "both.tar", "both.tar.b64", "wip", "idx", "mt", "setup", "err", "session.json"))
    run_cmd = (f"cd {w} || {{ echo \"<<<1||>>>\"; exit 0; }}; {reset}" + (f"echo {route_b64} | base64 -d > {route} && [ \"$(wc -c < {route})\" = {len(routing_cfg) if routing_cfg is not None else 0} ] || {{ echo '<<<97||>>>'; exit 0; }}; " if route_b64 else "") + (f"echo {key_b64} | base64 -d > {keyfile}; " if key_b64 else "") + f"rm -f {clear_results}; T0=$(date +%s); {box_env}( {cmd} ) > {TMP}/{tid}.log 2>&1 & P=$!; python3 -c \"$(echo {sampler} | base64 -d)\" $P $T0 > {TMP}/{tid}.res 2>/dev/null & M=$!; wait $P; R=$?; wait $M; {own_cmd}echo \"<<<$R|{tail}|$({HEADS})>>>\"")
    if attach: out = b.bg_wait(did, attach["bg"], attach["end"])
    else:
        if before_run: before_run()
        beat(did); kw = {"env": env} if env else {}
        if on_start:
            kw["bg"] = f"{TMP}/bg{time.time_ns()}"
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
    except Exception as exc: logging.getLogger(__name__).debug("box heads parse failed: %s", type(exc).__name__)
    reset_ran = True   # exit 0 can only follow the reset; any other exit has to prove it, or the tree is still the previous job's
    if reset_base and rc != 0:
        try: reset_ran = drs(did, f"test -f {TMP}/{tid}.base && echo '<<<ok>>>' || echo '<<<no>>>'", 60)[1].strip() == "ok"
        except Exception: reset_ran = False
    if lane_refs is not None and reset_ran:
        try:
            if before is None: raise RuntimeError("refs before the run unread")
            at, carries = _bring_refs(b, did, w, tid, tree_path, branch, head, before, lane_refs, history, heads, ignore=st.get("ignore", ()))
            if carries and not history: lane_refs["moved"].pop(at[11:], None)
            if not history and lane_refs.get("moved"): lane_refs.update(moved={}, error="snapshot without history, cannot bring back " + ", ".join(lane_refs["moved"]))
        except Exception as e:
            if lane_refs.get("seen") or any(x.startswith("lane/") and x != branch for x in branches):
                lane_refs["error"] = f"lane branches unread: {type(e).__name__}: {e}"[:200]
            else: lane_refs["warn"] = "box branches unread: any branch the brief did not name is lost"
    from_job = bool(lane_refs and lane_refs.get("from_job"))
    if collect_patch and reset_ran:
        own_tip = ((lane_refs or {}).get("own") or {}).get("tip")
        own_only = bool(own_tip and own_tip != (heads[2] if heads else ""))
        boot = (lane_refs or {}).get("boot")
        since = _safe_diff(tid, EXCL, shlex.quote(own_tip), tree=True, base_ref=shlex.quote(boot) if boot else None) if own_only else _safe_diff(tid, EXCL)
        if from_job:
            ref = shlex.quote(f"refs/heads/{branch}")
            safe_ref_diff = _safe_diff(tid, EXCL, ref)
            since = (f"git diff --cached --binary HEAD {EXCL} > {TMP}/{tid}.wip && (export GIT_INDEX_FILE={TMP}/{tid}.idx; git read-tree {ref} || exit 1; if [ -s {TMP}/{tid}.wip ] && ! git apply --cached --3way {TMP}/{tid}.wip >/dev/null 2>&1; then git read-tree {ref}; {safe_ref_diff}; exit 1; fi; {safe_ref_diff})")
        if drs(did, f"test -d {shlex.quote(w)} && test -f {TMP}/{tid}.log && echo '<<<ok>>>' || echo '<<<no>>>'", 60)[1].strip() != "ok":
            raise RuntimeError("box lost the run's output: the job, or a test it ran, cleaned /tmp or killed the run")
        out = drs(did, f"cd {w} && {{ rm -f .git/index.lock; git add -A && {since}; }} 2>{TMP}/{tid}.err; st=$?; tar czf {TMP}/{tid}.files.tgz {collect or '--files-from /dev/null'} 2>/dev/null; P={TMP}/{tid}.patch; F={TMP}/{tid}.files.tgz; if [ $(cat $P $F | wc -c) -le {INLINE if hasattr(b, 'release') else 12_000} ]; then echo \"<<<$st|$(base64 -w0 $P)|$(base64 -w0 $F)>>>\"; else tar cf {TMP}/{tid}.both.tar $P $F 2>/dev/null; echo \"<<<$st>>>\"; fi", 500)[1]
        out, *inline = out.strip().split("|")
        if out != "0" and not from_job:
            why = f"box work could not be read back (git exit {out[:20]}): " + " ".join(drs(did, f"echo \"<<<$(tail -c 300 {TMP}/{tid}.err)>>>\"", 60)[1].split())
            if rc != 124: raise RuntimeError(why)
            log, patch, files = f"{log}\n{why}\n", b"", b""   # out of time: the log is what is left of the run
        else:
            if from_job and out != "0": lane_refs.setdefault("error", "uncommitted box work did not apply to the job branch: not in the patch")
            if inline:
                patch, files = map(base64.b64decode, inline)
            else:
                both = get(did, f"{TMP}/{tid}.both.tar")
                patch, files, got_p, got_f, members = b"", b"", False, False, 0
                try:
                    with tarfile.open(fileobj=io.BytesIO(both)) as t:
                        for m in t.getmembers():
                            if not m.isfile(): continue
                            members += 1
                            data = t.extractfile(m).read()
                            if m.name.endswith(".patch"): patch, got_p = data, True
                            elif m.name.endswith(".files.tgz"): files, got_f = data, True
                except Exception as e:
                    raise RuntimeError(f"box work archive unreadable: {type(e).__name__}: {e}") from None
                if not got_p: raise RuntimeError("box work archive missing the patch member")
                if not got_f and members: raise RuntimeError("box work archive missing the files member")
    else:
        patch, files = b"", b""
    if transcript is not None and reset_ran:
        try:
            raw = _collect_transcript(b, did, tid, w)
            if raw: pathlib.Path(transcript).write_text(secrets.scrub(raw.decode(errors="replace"), values=secrets.env_secret_values(env)))
        except Exception as exc: logging.getLogger(__name__).debug("box transcript collect failed: %s", type(exc).__name__)
    if cleanup and not hasattr(b, "release"): drs(did, f"rm -rf {w} {TMP}/{tid}.*; echo '<<<>>>'", 60)
    step("fetch")
    refs = _refs_copy(lane_refs)
    return rc, (f"[setup] {installed.strip()}\n" if include_setup and installed.strip() else "") + log, patch, files, refs


def run_job(did, tid, tree_path, cmd, collect, timeout, paths="", backend=None, branches=(), env=None, extra_paths=(), include_setup=True, history=None, collect_patch=True, lane_refs=None, snapshot=None, before_run=None, attach=None, on_start=None, routing_cfg=None, transcript=None, key_b64=None, ctx=None):
    """Returns (exit code, log text, patch bytes, files tar bytes) for a job in a box; before_run runs once.
    on_start gets the run state just before a detached launch; attach (that state) collects this job without starting it again."""
    b = backend or devin
    if ctx is None:
        ctx = BoxContext(lane="", job_id=tid, tree_path=tree_path, box=b,
                         exec=getattr(b, "drs", None), branch=(branches[0] if branches else ""), env=dict(env or {}), extra_paths=tuple(extra_paths or ()))
    else:
        b, tid, tree_path = ctx.box or b, ctx.job_id or tid, ctx.tree_path if ctx.tree_path is not None else tree_path
        env, extra_paths = (dict(ctx.env) if ctx.env else env), (ctx.extra_paths or extra_paths)
        branches = branches or ((ctx.branch,) if ctx.branch else ())
    step = getattr(b, "step", lambda name: None)
    beat = getattr(b, "touch", None) or (lambda did: None)
    beat(did)
    st = attach["run"] if attach else _boot(b, did, f"{tid}-{time.time_ns():x}", tree_path, cmd, paths, extra_paths, branches, history, snapshot, lane_refs, step, beat)
    rc, log, patch, files, _refs = _run_box_job(b, did, st, tid, tree_path, cmd, collect, timeout, branches=branches, env=env, collect_patch=collect_patch,
                                                lane_refs=lane_refs, before_run=before_run, attach=attach, on_start=on_start, include_setup=include_setup,
                                                routing_cfg=routing_cfg, transcript=transcript, key_b64=key_b64)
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


def _reset_base_of(spec, attach, cur_att, st, tid=""):
    """A member's box reset base: its own start commit when its worktree branched off a prior job's branch (a -cont/-retry resume),
    else the group's boot base as before; the primary and a resumed member keep the old base."""
    stx = attach["run"] if cur_att else st
    if cur_att or str(spec.get("id") or "") == str(tid or ""): return stx.get("base") or st.get("head")
    base = stx.get("base") or st.get("head")
    start = ((spec.get("task") or {}).get("start")) or ""
    return start if start and start != base else base


def run_group(did, tid, tree_path, jobs, timeout, paths="", backend=None, branches=(), env=None, extra_paths=(), include_setup=True, history=None,
              collect_patch=True, lane_refs=None, snapshot=None, before_run=None, routing_cfg=None, transcript=None, on_result=None, public_only=False, key_b64=None,
              attach=None, on_start=None):
    """Run same-project job dicts in sequence after one snapshot/boot; each dict carries id, cmd, branch and optional collect/timeout.
    The primary (id == tid) runs last; every other result goes to on_result as its job ends. Returns the primary's run_job tuple plus
    a per-job result list in jobs order. Member branches are patch readbacks, not promoted refs.
    attach: the group box record of a restarted runner; its current member is waited for on the same box and the rest run after it."""
    if not jobs: raise ValueError("run_group needs at least one job")
    b = backend or devin
    step = getattr(b, "step", lambda name: None)
    beat = getattr(b, "touch", None) or (lambda did: None)
    drs = b.drs
    beat(did)
    shared = None
    resumed = bool(attach and isinstance(attach.get("group"), dict))
    if resumed:
        st = dict(attach["run"])   # same box, same work dir: do not snapshot/boot it again
        top = _project_top(tree_path)
        if project_shared_inputs(top):   # the boot's snapshot is still on the box: only restore it before each member
            key = hashlib.sha1(str(top).encode()).hexdigest()[:12]
            shared = (key, f"{TMP}/swarm-shared/{key}")
            prefix = f"export SWARM_SHARED={shlex.quote(shared[1])}; "
            jobs = [dict(x, cmd=prefix + str(x.get("cmd") or "")) for x in jobs]
    else:
        try:
            top = _project_top(tree_path)
            staged = stage_shared_inputs(b, did, top, public_only)
        except Exception as e:
            raise RuntimeError(f"shared inputs refused for this group: {e}") from None
        if staged:
            shared = staged
            prefix = f"export SWARM_SHARED={shlex.quote(staged[1])}; "
            jobs = [dict(x, cmd=prefix + str(x.get("cmd") or "")) for x in jobs]
        boot_cmd = "\n".join(str(x.get("cmd") or "") for x in jobs)
        st = _boot(b, did, f"{tid}-{time.time_ns():x}", tree_path, boot_cmd, paths, extra_paths, branches, history, snapshot, lane_refs, step, beat)
    ids = [str(x.get("id") or tid) for x in jobs]; main = ids.index(tid) if tid in ids else 0
    order = sorted(range(len(jobs)), key=lambda n: ids[n] == tid)
    done, err, skip = {}, None, {str(x.get("branch") or st["branch"]) for x in jobs}
    ran_new = [False]
    cur_id = (attach.get("group") or {}).get("current") if resumed else None
    agent37_short = getattr(b, "__name__", "") == "swarm.boxes.agent37"
    try:
        for i, n in enumerate(order):
            spec, one_refs = jobs[n], {} if lane_refs is not None else None
            branch = str(spec.get("branch") or st["branch"])
            if shared:
                rc0, said0 = drs(did, _restore_shared_cmd(shared[0]), 120)
                if (said0 or "").strip() != "ok": raise RuntimeError(f"shared inputs did not restore before {ids[n]}: {(said0 or '')[:120]}")
            cur_att = attach if (resumed and ids[n] == cur_id) else None
            run_st = dict(attach["run"]) if cur_att else dict(st, tid=f"{st['tid']}-{i}-{os.urandom(4).hex()}", branch=branch, ignore=skip)   # no job can guess the next one's reset marker
            br = None
            if not cur_att and before_run and not ran_new[0]: ran_new[0] = True; br = before_run
            secs = int(spec.get("timeout") or timeout)
            # Agent37's short runs stay attached; longer ones and other backends keep the group record and detach.
            detach = not (agent37_short and secs <= 500)
            member_on_start = (lambda st_, mid=ids[n]: on_start(st_, mid)) if on_start and not cur_att and detach else None
            rc, log, patch, files, refs = _run_box_job(b, did, run_st, ids[n], tree_path, spec["cmd"], spec.get("collect", ""),
                                                        secs, branches=branches, env=env, collect_patch=collect_patch,
                                            lane_refs=one_refs, before_run=br, attach=cur_att, on_start=member_on_start,
                                            include_setup=include_setup and i == 0,
                                            reset_base=_reset_base_of(spec, attach, cur_att, st, tid), cleanup=False,
                                                        routing_cfg=routing_cfg, transcript=transcript if n == main else None, key_b64=key_b64 if i == 0 else None)
            _merge_group_refs(lane_refs, refs, skip)
            done[n] = {"id": ids[n], "branch": branch, "rc": rc, "log": log, "patch": patch, "files": files, "refs": refs}
            if on_result and n != main:
                try: on_result(done[n])
                except Exception as e: err = err or e   # the jobs after it still run
    finally:
        if not hasattr(b, "release"): drs(did, f"rm -rf {st['w']} {TMP}/{st['tid']}.* {TMP}/{st['tid']}-*; echo '<<<>>>'", 60)
    if err: raise err
    return *(done[main][k] for k in ("rc", "log", "patch", "files")), [done[n] for n in range(len(jobs))]
