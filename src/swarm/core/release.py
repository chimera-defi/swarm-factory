"""Releases: code runs from ROOT/releases/<sha> behind the ROOT/current link, so a merge into main is not live until `swarm deploy`,
and `swarm deploy --back` undoes one. State stays in ROOT. The release a process started from stays on disk until it is pruned.
A release also carries a routing.snapshot.json of the live routing config, so `--back` can put it back only while nobody edited it since."""
import calendar, contextlib, fcntl, hashlib, io, os, pathlib, shutil, subprocess, sys, tarfile, time

from swarm.core.paths import CODE, ROOT

KEEP = 5
GRACE_S = 86400   # a pass or a deferred restart may still run from a release that was live this recently
SMOKE = "import sys; sys.path.insert(0, 'src'); from swarm import app, ops_loop; app.runner()"
OLD_SMOKE = "import run, ops_loop, merge_train, land_ready, swarm.core.notify, swarm.core.telemetry"   # releases made before 2026-12-27, for --back
OUTSIDE = "import sys; sys.path.insert(0, 'src'); from swarm.core.landing import ready"   # what a tool outside the release imports with its own python3: no dependency here


def _smoke(dst):
    """Import what a release starts: everything the runner and the maintenance passes load."""
    return OLD_SMOKE if (dst / "routing.py").exists() and not (dst / "src" / "swarm" / "ops_loop.py").exists() else SMOKE


def _git(root, *a, **k):
    """Return stdout and raise on a failed release command."""
    from swarm.core.landing import state as landing_state
    kw = {kk: vv for kk, vv in k.items() if kk in ("timeout", "env", "input", "stdin", "text", "errors", "config")}
    return landing_state.git_proc(root, *a, check=True, text=False, **kw).stdout


def current(root=ROOT):
    """sha12 of the live release, "" when the service still runs from the checkout."""
    p = pathlib.Path(root) / "current"
    return os.path.basename(os.readlink(p)) if p.is_symlink() else ""


def running(root=ROOT):
    """sha12 of the release the runner started from, "" when it never ran from one."""
    try: return (pathlib.Path(root) / "releases" / "RUNNING").read_text().strip()
    except OSError: return ""


def mark_running(root=ROOT):
    """Called by the runner at start: which release it is."""
    f = pathlib.Path(root) / "releases" / "RUNNING"
    if (CODE / "STATE_ROOT").exists(): f.parent.mkdir(parents=True, exist_ok=True); f.write_text(CODE.name + "\n")
    else: f.unlink(missing_ok=True)


def behind(root=ROOT):
    """Commits on main that are not live yet; 0 when the service runs from the checkout."""
    live = current(root)
    try: return int(_git(root, "rev-list", "--count", "--first-parent", f"{live}..main")) if live else 0
    except (subprocess.CalledProcessError, ValueError): return 0


def history(root=ROOT):
    try: return [l.split("\t") for l in (pathlib.Path(root) / "releases" / "LOG.tsv").read_text().splitlines()]
    except OSError: return []

HOLD_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _hts(ts):
    return time.strftime(HOLD_FMT, time.gmtime(ts))


def _hparse(text):
    try: return calendar.timegm(time.strptime(text, HOLD_FMT))
    except ValueError: return None


def holds(root=ROOT):
    try: return [l.split("\t") for l in (pathlib.Path(root) / "releases" / "HOLDS.tsv").read_text().splitlines() if l]
    except OSError: return []


def _hold_append(root, *cells):
    p = pathlib.Path(root) / "releases" / "HOLDS.tsv"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f: f.write("\t".join(cells) + "\n")


def mark_started(root=ROOT, now=None):
    """Runner start row: which release the service runs. Never raises."""
    try: _hold_append(root, _hts(time.time() if now is None else now), "start", running(root) or "checkout", "")
    except (OSError, ValueError): pass


def sync_hold(root=ROOT, now=None):
    """Append hold-on/hold-off rows as DRAIN appears and disappears, closing a hold left open across a restart. Never raises."""
    try:
        root = pathlib.Path(root); now = time.time() if now is None else now
        rows = [r for r in holds(root) if len(r) >= 4]
        last = next((r for r in reversed(rows) if r[1] in ("hold-on", "hold-off")), None)
        drain = root / "DRAIN"
        if drain.exists():
            mtime = drain.stat().st_mtime
            if last and last[1] == "hold-on" and _hparse(last[0]) == int(mtime): return
            if last and last[1] == "hold-on": _hold_append(root, _hts(mtime), "hold-off", "", "")
            reason = (drain.read_text(errors="replace").splitlines() or ["manual"])[0].strip() or "manual"
            _hold_append(root, _hts(mtime), "hold-on", "", reason)
        elif last and last[1] == "hold-on":
            _hold_append(root, _hts(now), "hold-off", "", "")
    except (OSError, ValueError): pass


def hold_pairs(rows, now):
    """Closed (start, end, reason) intervals from hold-on/hold-off rows; an open hold-on runs to now; start rows are ignored."""
    out, cur = [], None
    for r in rows:
        if len(r) < 4 or r[1] not in ("hold-on", "hold-off"): continue
        t = _hparse(r[0])
        if t is None: continue
        if r[1] == "hold-on":
            if cur: out.append((cur[0], t, cur[1]))
            cur = (t, r[3] or "manual")
        elif cur:
            out.append((cur[0], max(cur[0], t), cur[1])); cur = None
    if cur: out.append((cur[0], max(cur[0], now), cur[1]))
    return out


def _mins(sec):
    return int(round(sec / 60.0))


def upgrade_lines(root=ROOT, now=None):
    """Two status lines for the UTC day: upgrades merged->running and time job starts were held. [] when no HOLDS.tsv."""
    rows = holds(root)
    if not rows: return []
    now = time.time() if now is None else now
    t = time.gmtime(now); day0 = calendar.timegm((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, 0))
    pairs = hold_pairs(rows, now)
    by = {}
    for a, b, reason in pairs:
        dur = min(b, now) - max(a, day0)
        if dur <= 0: continue
        acc = by.setdefault(reason, [0.0, 0]); acc[0] += dur; acc[1] += 1
    total = sum(v[0] for v in by.values())
    parts = ", ".join(f"{r} {_mins(v[0])} min x {v[1]}" for r, v in by.items())
    hold_line = f"starts held today: {_mins(total)} min" + (f" ({parts})" if parts else "")
    starts = [(ts, r[2]) for r in rows if len(r) >= 3 and r[1] == "start" for ts in [_hparse(r[0])] if ts is not None]
    merges = []
    try:
        out = _git(root, "log", "--first-parent", "--merges", "--format=%H\t%ct", "--since", f"@{int(day0)}", "--until", f"@{int(now + 1)}", "main").decode()
        merges = [(c, int(ct)) for c, ct in (l.split("\t") for l in out.splitlines() if "\t" in l) if float(ct) >= day0]
    except (subprocess.CalledProcessError, ValueError, UnicodeDecodeError): pass
    first = {}
    if starts and merges:
        names = sorted({r for _, r in starts if r})
        full = {}
        try:
            found = subprocess.run(["git", "-C", str(root), "cat-file", "--batch-check=%(objectname)"], input="".join(x + "^{commit}\n" for x in names),
                                   capture_output=True, text=True, timeout=60).stdout.splitlines()
            full = {x: o for x, o in zip(names, found) if o and " " not in o}
            graph = _git(root, "rev-list", "--parents", "--all").decode()
        except (OSError, subprocess.CalledProcessError, UnicodeDecodeError): graph = ""
        parents = {c: p for c, *p in (line.split() for line in graph.splitlines())}
        for ts, name in starts:
            stack = [full.get(name)]
            while stack:
                c = stack.pop()
                if c in parents and c not in first:
                    first[c] = ts; stack.extend(parents[c])
    delays = [max(0.0, first[c] - ts) for c, ts in merges if c in first]
    running_n = len(delays)
    ds = sorted(delays)
    med = (ds[(len(ds) - 1) // 2] + ds[len(ds) // 2]) / 2 if ds else 0
    mx = max(delays) if delays else 0
    first_start = min((ts for ts, _ in starts), default=None)
    waits = [max(0.0, now - ts) for c, ts in merges if c not in first and (first_start is None or ts >= first_start)]
    old = max(waits) if waits else 0
    up_line = (f"upgrades today: {len(merges)} merged, {running_n} running (merged->running median {_mins(med)} min, max {_mins(mx)}), "
               f"{len(waits)} waiting (oldest {_mins(old)} min)")
    return [up_line, hold_line]


@contextlib.contextmanager
def lock(root=ROOT):
    from swarm.core.landing import state as landing_state
    (pathlib.Path(root) / "releases").mkdir(exist_ok=True)
    with landing_state.hold_lock(pathlib.Path(root) / "releases" / ".lock"):
        yield


def _as_timer(cmd, cwd):
    """Run cmd as a timer would: none of our own uv environment, or a release that cannot build its own would pass."""
    env = {k: v for k, v in os.environ.items() if k not in ("SWARM_ROOT", "PYTHONPATH", "SWARM_UV_RUN", "VIRTUAL_ENV")}
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", os.defpath).split(os.pathsep) if sys.prefix == sys.base_prefix or p != os.path.join(sys.prefix, "bin"))
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=300)


def _check(name, cmd, cwd):
    try: r = _as_timer(cmd, cwd)
    except subprocess.TimeoutExpired: raise SystemExit(f"deploy: {name} did not start in 300 s, nothing changed")
    if r.returncode: raise SystemExit(f"deploy: {name} does not start, nothing changed: {(r.stderr.strip().splitlines() or ['?'])[-1]}")


def python(dst):
    """The python units run a release with: its own environment, exactly the versions in its uv.lock. Built once, kept with the release."""
    py, done = dst / ".venv" / "bin" / "python", dst / ".venv" / "BUILT"
    if not (dst / "uv.lock").exists():
        if (dst.parent.parent / "current" / ".venv").exists(): raise SystemExit(f"deploy: {dst.name} has no uv.lock, and the units run a release's own python; nothing changed")
        return shutil.which("python3", path=os.defpath) or sys.executable
    if not done.exists():   # a sync that was cut off is finished, not trusted
        _check(f"environment of {dst.name}", ["uv", "sync", "--frozen", "--no-dev", "--no-install-project", "-q"], dst)
        _check(dst.name, [str(py), "-c", _smoke(dst)], dst); done.touch()
    return str(py)


def build(sha="main", root=ROOT):
    """Unpack sha into releases/, check it, return its name. Only a release with a VERIFIED file passed; anything else is built again."""
    root = pathlib.Path(root)
    try: name = _git(root, "rev-parse", "--short=12", sha + "^{commit}").decode().strip()
    except subprocess.CalledProcessError: raise SystemExit(f"deploy: no commit {sha!r} in {root}") from None
    dst = root / "releases" / name
    if (dst / "VERIFIED").exists(): python(dst); return name
    shutil.rmtree(dst, ignore_errors=True); dst.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(_git(root, "archive", name))) as t: t.extractall(dst, filter="data")
        (dst / "STATE_ROOT").write_text(str(root) + "\n")
        py = python(dst)
        if not (dst / ".venv").exists(): _check(name, [py, "-c", _smoke(dst)], dst)
        if (dst / "src" / "swarm" / "core" / "landing" / "ready.py").exists(): _check(f"{name} for tools outside it", [shutil.which("python3", path=os.defpath) or sys.executable, "-c", OUTSIDE], dst)
        if (dst / "swarm").exists(): _check(name, [str(dst / "swarm"), "--help"], dst)
        (dst / "VERIFIED").touch()
    finally:
        if not (dst / "VERIFIED").exists(): shutil.rmtree(dst, ignore_errors=True)
    return name


def point(name, why, root=ROOT):
    root = pathlib.Path(root)
    if not (root / "releases" / name).is_dir(): raise SystemExit(f"deploy: no release {name}")
    link = root / f".current.{os.getpid()}"
    link.symlink_to(f"releases/{name}"); os.replace(link, root / "current")   # one rename: no moment without a release
    with open(root / "releases" / "LOG.tsv", "a") as f: f.write(f"{time.strftime('%FT%H:%MZ', time.gmtime())}\t{name}\t{why}\n")
    rows, cut = history(root), time.strftime("%FT%H:%MZ", time.gmtime(time.time() - GRACE_S))
    recent = list(dict.fromkeys(r[1] for r in reversed(rows)))[:KEEP] + [r[1] for r, after in zip(rows, rows[1:]) if after[0] >= cut]
    for d in (root / "releases").iterdir():
        if d.is_dir() and not d.name.startswith(".") and d.name not in recent and d.name != running(root): shutil.rmtree(d, ignore_errors=True)


def routing_path(config_path=None):
    """The live routing config path: explicit config_path, else $SWARM_ROUTING (caller passes routing.PATH when unset)."""
    p = config_path or os.environ.get("SWARM_ROUTING")
    return pathlib.Path(p) if p else None


def _sha256(p):
    try: return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()
    except OSError: return ""


def _first_sha(p):
    """The first 64-hex token on any line of a sha256 file (sha256sum format), or "" when absent."""
    try: lines = pathlib.Path(p).read_text().splitlines()
    except OSError: return ""
    for line in lines:
        tok = line.split()
        if tok and len(tok[0]) == 64 and all(c in "0123456789abcdefABCDEF" for c in tok[0]): return tok[0]
    return ""


def snapshot(name, prev="", root=ROOT, config_path=None):
    """Copy the live routing config into the release as routing.snapshot.json, with routing.snapshot.sha256 naming its digest
    (and the previous release's recorded digest, when there is one) so `back` can tell an edited file from an untouched one."""
    src, dst = routing_path(config_path), pathlib.Path(root) / "releases" / name
    if not src or not src.exists() or not dst.is_dir(): return
    try: data = src.read_bytes()
    except OSError: return
    (dst / "routing.snapshot.json").write_bytes(data)
    shutil.copymode(src, dst / "routing.snapshot.json")
    lines = [f"{hashlib.sha256(data).hexdigest()}  routing.snapshot.json"]
    psha = _first_sha(pathlib.Path(root) / "releases" / prev / "routing.snapshot.sha256") if prev else ""
    if psha: lines.append(f"{psha}  releases/{prev}/routing.snapshot.json")
    (dst / "routing.snapshot.sha256").write_text("\n".join(lines) + "\n")


def _reads(release, config):
    """True when the release's own code loads this config file, False when it refuses it, None when that cannot be asked."""
    if not (release / "src/swarm/core/config.py").exists(): return None
    code = "import sys; sys.path.insert(0, 'src'); from swarm.core import config; config.load(sys.argv[1], strict=True)"
    try: return _as_timer([python(release), "-c", code, str(config)], release).returncode == 0
    except subprocess.TimeoutExpired: return None


def restore_routing(target, cur, root=ROOT, config_path=None):
    """Put the target release's routing.snapshot.json back on the live path, but only while the live file is byte-for-byte what it
    was when the current release was deployed, and only when the target release cannot read it (a schema change). Otherwise it
    stays, and the saved copy is named: an edit made before the current deploy looks untouched and must not be undone."""
    root = pathlib.Path(root)
    snap = root / "releases" / target / "routing.snapshot.json"
    if not snap.exists(): return
    live, want = routing_path(config_path), _first_sha(root / "releases" / cur / "routing.snapshot.sha256") if cur else ""
    if not live: return
    if not want:
        print(f"deploy: no routing snapshot digest recorded for release {cur or 'checkout'}; leaving {live} untouched ({snap} not restored)", file=sys.stderr)
        return
    with open(live.with_suffix(".lock"), "a") as lk:   # config.save_routing's lock: a concurrent save is never overwritten
        fcntl.flock(lk, fcntl.LOCK_EX)
        if _sha256(live) != want:
            print(f"deploy: {live} was edited since release {cur} was deployed; NOT restoring {snap}: compare the two files by hand", file=sys.stderr)
            return
        if _sha256(snap) == want: return   # nothing to change
        if _reads(snap.parent, live):
            print(f"deploy: {live} left as it is, release {target} reads it; its copy from that deploy is {snap}")
            return
        kept = live.with_name(f"{live.name}.before-back"); shutil.copy2(live, kept)
        tmp = live.with_name(f"{live.name}.tmp.{os.getpid()}"); tmp.write_bytes(snap.read_bytes())
        shutil.copymode(live, tmp); os.replace(tmp, live)
    print(f"deploy: restored {live.name} from release {target} ({snap}); the replaced file is {kept}")


def back(root=ROOT, config_path=None):
    """Point at the release that was live before this one; two calls in a row go back two. Restores its routing snapshot when the live file is untouched."""
    stack = []
    for _, name, why in history(root):
        if why == "back": stack = stack[:-1] or stack
        elif not stack or stack[-1] != name: stack.append(name)
    if len(stack) < 2: raise SystemExit("deploy: no earlier release")
    target, cur = stack[-2], current(root) or stack[-1]
    point(build(target, root), "back", root)   # built again if it was pruned
    restore_routing(target, cur, root, config_path=config_path)
    return target


def main(a, root=ROOT, config_path=None):
    if a.list:
        for r in history(root): print("\t".join(r))
        return print(f"current: {current(root) or 'checkout'}")
    if not (pathlib.Path(root) / ".git").exists(): raise SystemExit(f"deploy: {root} is not a git checkout; releases are built from its commits (a wheel install is upgraded with pip)")
    for d in ("queue", "taken", "done", "out", "work"): (pathlib.Path(root) / d).mkdir(exist_ok=True)   # a fresh clone has no state yet
    with lock(root):
        old = current(root)
        if a.back:
            name = back(root, config_path=config_path)
        else:
            name = build(a.sha, root)
            snapshot(name, old, root, config_path=config_path)
            if name != old: point(name, "deploy", root)
    print(f"current: {old or 'checkout'} -> {name}. Timers and the swarm command use it from their next start; the runner after `swarm restart`.")
