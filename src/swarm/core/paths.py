"""Where the swarm's code is (CODE) and where its state is (ROOT): queue, history and logs live in ROOT.
The same directory in a plain checkout. A release made by deploy carries a STATE_ROOT file naming the state directory. Installed as a wheel, CODE is the
package folder and ROOT is swarm-factory in the user's state folder. SWARM_ROOT overrides all of them."""
import hashlib, json, os, pathlib, re, subprocess, sys, threading, time

_PKG = pathlib.Path(__file__).resolve().parents[1]
WHEEL = _PKG.parent.name != "src"   # a checkout, a release and a box copy all hold src/swarm
CODE = _PKG if WHEEL else _PKG.parents[1]
if os.environ.get("SWARM_TEST") or os.path.basename(sys.argv[0]).startswith("test_") or "pytest" in sys.modules:   # no test reaches the live queue
    sys.path.append(str(CODE / "tests"))
    try: import testguard; testguard.install()
    except ModuleNotFoundError: pass   # a test copied only some files, or a wheel
CHAIN = re.compile(r"(-cont|-retry|-rq\d*|-again\d*|-r\d+)+$")
MAX_ID = 81   # cli.py ID_RE: one leading character plus 2..80 more, so 81 characters in all
_RV_SUFFIX = re.compile(r"(?:-(?:cont|retry|rq\d*|again\d*|r\d+|nodiff))+$")
_RV_RETRY = re.compile(r"-rq(?:-rq|-retry|-cont)*$")


def _fit_core(core, budget):
    """core inside budget chars, stable and unique: a too-long id keeps a readable head and a short sha1 of the full id."""
    core = str(core or "x")
    budget = max(1, int(budget))
    if len(core) <= budget and "--" not in core: return core
    digest = hashlib.sha1(core.encode()).hexdigest()[:8]
    if budget <= len(digest): return digest[:budget]
    head = core[:budget - len(digest) - 1].rstrip("-")
    if not head: return digest[:budget]
    return f"{head}-{digest}"[:budget].rstrip("-") or digest[:budget]


def id_name(name, fallback="repo"):
    """A repo/checkout name as an id core: lowercase, [a-z0-9._-] only, single separators, no edge separators."""
    s = re.sub(r"[^a-z0-9._-]+", "-", str(name or "").lower())
    s = re.sub(r"([._-])\1+", r"\1", s).strip("._-")
    return s or fallback


def fit_id(prefix, core, suffix=""):
    """prefix+core+suffix inside cli.py's ID_RE (81 chars, no '--'): an id that already fits is unchanged; a long one keeps the prefix and suffix other code reads, with a stable short hash of the full core in the middle."""
    core = str(core or "x")
    plain = f"{prefix}{core}{suffix}"
    if len(plain) <= MAX_ID and "--" not in plain: return plain
    core = core.strip("-") or "x"
    budget = MAX_ID - len(prefix) - len(suffix)
    out = f"{prefix}{_fit_core(core, budget)}{suffix}"
    return re.sub(r"-{2,}", "-", out)


def fit_parts_id(prefix, *parts, suffix=""):
    """prefix + '-' joined parts + suffix inside MAX_ID; the last part is the source id other code reads as a suffix, so earlier parts are shortened first."""
    parts = [str(x) for x in parts if str(x)]
    plain = f"{prefix}{'-'.join(parts)}{suffix}"
    if len(plain) <= MAX_ID and "--" not in plain: return plain
    if len(parts) > 1:
        tail = parts[-1]; head = "-".join(parts[:-1])
        room = MAX_ID - len(prefix) - len(tail) - len(suffix) - 1
        if room >= 1:
            out = f"{prefix}{_fit_core(head, room)}-{tail}{suffix}"
            if len(out) <= MAX_ID and "--" not in out: return out
    return fit_id(prefix, "-".join(parts), suffix)


def review_retry_id(fam, n=1):
    """rv-<fam>-rq*n inside cli.py's id rule: a long family keeps a readable head and a short hash of the full family."""
    return fit_id("rv-", fam, "-rq" * n)


def _review_core(stem, prefix="rv-"):
    if not stem.startswith(prefix): return None, ""
    rest = stem[len(prefix):]
    core = _RV_SUFFIX.sub("", rest)
    return core, rest[len(core):]


def review_retry_tail(stem, fam, prefix="rv-"):
    """The retry tail of a review id of fam (rv-fam-rq...), or "" when stem is not that retry; a shortened retry of a long fam matches too."""
    if stem.startswith(prefix):
        rest = stem[len(prefix):]
        if rest.startswith(fam) and _RV_RETRY.fullmatch(rest[len(fam):]): return rest[len(fam):]
    core, tail = _review_core(stem, prefix)
    if core is None or not core or not _RV_RETRY.fullmatch(tail): return ""
    if core == fam: return tail
    base = _fit_core(fam.strip("-") or "x", max(1, MAX_ID - len(prefix) - len(tail)))
    if core == base: return tail
    return ""


def review_stem_matches(stem, fam, prefix="rv-"):
    """True when stem is a review brief/log id for branch family fam, including a shortened retry/base id of a long family."""
    if stem.startswith(prefix):
        rest = stem[len(prefix):]
        if rest == fam: return True
        if rest.startswith(fam) and _RV_SUFFIX.fullmatch(rest[len(fam):]): return True
    core, _ = _review_core(stem, prefix)
    if core is None: return False
    if core == fam or core == _fit_core(fam.strip("-") or "x", MAX_ID - len(prefix)): return True
    return bool(review_retry_tail(stem, fam, prefix))


def review_starts(fam, prefix="rv"):
    """Job-name prefixes to search a listing for reviews of fam, including shortened retry ids of a long family."""
    core = fam.strip("-") or "x"
    out = [f"{prefix}-{fam}", f"{prefix}-{_fit_core(core, MAX_ID - len(prefix) - 1)}"]
    for n in range(1, 40):
        suffix = "-rq" * n
        keep = MAX_ID - len(prefix) - 1 - len(suffix)
        if keep < 1: break
        out.append(f"{prefix}-{_fit_core(core, keep)}")
        if keep == 1: break
    return list(dict.fromkeys(out))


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
    where = "" if CODE.resolve() == ROOT.resolve() else f" of {ROOT}"
    raise SystemExit(f"{what}: {CODE} is a copy, not the installed swarm{where}: nothing done")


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
