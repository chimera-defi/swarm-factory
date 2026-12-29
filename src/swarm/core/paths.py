"""Where the swarm's code is (CODE) and where its state is (ROOT): queue, history and logs live in ROOT.
The same directory in a plain checkout. A release made by deploy carries a STATE_ROOT file naming the state directory. Installed as a wheel, CODE is the
package folder and ROOT is swarm-factory in the user's state folder. SWARM_ROOT overrides all of them."""
import json, os, pathlib, re, subprocess, sys, threading, time

_PKG = pathlib.Path(__file__).resolve().parents[1]
WHEEL = _PKG.parent.name != "src"   # a checkout, a release and a box copy all hold src/swarm
CODE = _PKG if WHEEL else _PKG.parents[1]
if os.environ.get("SWARM_TEST") or os.path.basename(sys.argv[0]).startswith("test_") or "pytest" in sys.modules:   # no test reaches the live queue
    sys.path.append(str(CODE / "tests"))
    try: import testguard; testguard.install()
    except ModuleNotFoundError: pass   # a test copied only some files, or a wheel
CHAIN = re.compile(r"(-cont|-retry|-rq\d*|-again\d*|-r\d+)+$")


def job_of(root, tid, chain=CHAIN):
    """tid without its chain suffixes. A job's own id may end in -rN: when no brief has the stripped name, the shortest -rN name that has one is the job."""
    short, tid = chain.sub("", tid or ""), tid or ""
    has = lambda name: any(os.path.exists(os.path.join(root, d, f"{name}.md")) for d in ("done", "queue", "taken", "queue-parked", "queue-merged"))
    names = [tid[:m.end()] for m in re.finditer(r"-r\d+(?=-|$)", tid) if m.end() > len(short)]
    return next((n for n in names if not has(short) and has(n)), short)


def state_root(code=CODE):
    if env := os.environ.get("SWARM_ROOT"):
        return pathlib.Path(env).resolve()
    try:
        return pathlib.Path((code / "STATE_ROOT").read_text().strip())
    except OSError:
        if not WHEEL: return code
    return pathlib.Path(os.environ.get("XDG_STATE_HOME") or pathlib.Path.home() / ".local" / "state") / "swarm-factory"


ROOT = state_root()

_QUOTA_REPORTS = {}   # reports dir -> (mtime_ns, names): it holds thousands of job files and every pick listed it several times


def quota_reports(root):
    """The reports/QUOTA_CHROME_*.md files of root, listed again only when the directory's mtime moves."""
    d = pathlib.Path(root) / "reports"
    try: m = d.stat().st_mtime_ns
    except OSError: return []
    hit = _QUOTA_REPORTS.get(str(d))
    if not hit or hit[0] != m:
        try: hit = (m, [n for n in os.listdir(d) if n.startswith("QUOTA_CHROME_") and n.endswith(".md")])
        except OSError: return []
        if time.time_ns() - m > 50_000_000: _QUOTA_REPORTS[str(d)] = hit   # a second write inside one clock tick keeps the mtime
    return [d / n for n in hit[1]]


def installed():
    """True when this code is what the swarm runs: the state directory's current release names that directory, and this file is in it."""
    if WHEEL: return True   # a wheel is its own release: there is no current link to name it
    try:
        named = pathlib.Path((ROOT / "current" / "STATE_ROOT").read_text().strip()).resolve()
    except OSError:
        return False
    return named == ROOT.resolve() and (CODE == named or CODE.parent == named / "releases")


def only_installed(what):
    """Entry points that act (start jobs, send, restart, merge, remove) call this first: a worktree or scratch copy stops here.
    SWARM_COPY_ACTS=1 is for a test whose commands are all fakes."""
    if installed() or os.environ.get("SWARM_COPY_ACTS") == "1":
        return
    raise SystemExit(f"{what}: {CODE} is a copy, not the installed swarm of {ROOT}: nothing done")


def _local_origin(url, cwd):
    url = (url or "").strip()
    if url.startswith("file://"): return url[7:] or None
    if "://" in url: return None
    p = os.path.expanduser(url)
    if not os.path.isabs(p): p = os.path.join(cwd, p)
    return os.path.realpath(p) if os.path.isdir(p) else None


def _origin_basename(url):
    return re.split(r"[/:]", (url or "").rstrip("/"))[-1].removesuffix(".git")


def git_repo(cwd, *, timeout=2):
    """Repository name of a job's cwd: remote origin basename (a local-path origin resolves to that checkout's own origin), else the main checkout folder from --git-common-dir; '' outside a repository or on any git failure. Never raises."""
    c = os.path.expanduser(str(cwd or "").strip())
    if not c or not os.path.isdir(c): return ""
    env = {"PATH": os.environ.get("PATH", ""), "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    def run(path, *args):
        try:
            r = subprocess.run(["git", "--no-optional-locks", "-C", str(path), *args], capture_output=True, text=True,
                               timeout=timeout, stdin=subprocess.DEVNULL, env=env)
            return r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError, ValueError): return ""
    url = run(c, "config", "--get", "remote.origin.url")
    seen = set()
    while url:
        local = _local_origin(url, c)
        if local is None:
            return _origin_basename(url)
        if local in seen or len(seen) >= 2: break
        seen.add(local); url = run(local, "config", "--get", "remote.origin.url")
        if not url: return os.path.basename(local.rstrip("/")).removesuffix(".git")
    common = run(c, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common: return ""
    base = os.path.basename(common.rstrip("/"))
    return os.path.basename(os.path.dirname(common.rstrip("/"))) if base == ".git" else base.removesuffix(".git")


def job_config_home():
    """XDG_CONFIG_HOME for a keyed host job: ~/.config by symlink, without the host opencode.json, whose instruction files
    opencode adds to the job's own list (no inline setting can drop them)."""
    home, real = ROOT / "jobcfg", pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or pathlib.Path.home() / ".config")
    (home / "opencode").mkdir(parents=True, exist_ok=True)
    if not (cfg := home / "opencode" / "opencode.json").exists():   # jobs start together: never truncate a file one is reading
        tmp = cfg.with_name(f"tmp.{os.getpid()}.{id(cfg)}")
        tmp.write_text('{"autoupdate": false, "share": "disabled", "snapshot": false}\n'); tmp.replace(cfg)
    for p in real.iterdir() if real != home and real.is_dir() else ():
        if p.name != "opencode":
            try: (home / p.name).symlink_to(p)
            except FileExistsError: pass
    return str(home)


def tool(name, root=None):
    """Path of one of our own scripts. Another root (a test's temp dir) gets its own path even when nothing is there: never our script on our state."""
    if root is not None and pathlib.Path(root) != ROOT: return pathlib.Path(root) / name
    return pathlib.Path(sys.executable).with_name(name) if WHEEL and name == "swarm" else CODE / name   # a wheel's command sits beside its python


def json_load(path, default=None):
    """Parsed JSON from a small state file, or default when missing, unreadable or invalid."""
    try: return json.loads(pathlib.Path(path).read_text(errors="replace"))
    except (OSError, ValueError): return default


def json_save(path, data, indent=2, sort_keys=True):
    """Write JSON atomically (a temp file of this process and thread beside path, then replace)."""
    p = pathlib.Path(path); tmp = p.with_name(f"{p.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try: tmp.write_text(json.dumps(data, indent=indent, sort_keys=sort_keys) + "\n"); tmp.replace(p)
    finally: tmp.unlink(missing_ok=True)
