"""Where the swarm's code is (CODE) and where its state is (ROOT): queue, history and logs live in ROOT.
The same directory in a plain checkout. A release made by deploy carries a STATE_ROOT file naming the state directory; SWARM_ROOT overrides both."""
import json, os, pathlib, re, shutil

CODE = pathlib.Path(__file__).resolve().parents[3]
CHAIN = re.compile(r"(-cont|-retry|-rq)+$")


def state_root(code=CODE):
    if env := os.environ.get("SWARM_ROOT"):
        return pathlib.Path(env).resolve()
    try:
        return pathlib.Path((code / "STATE_ROOT").read_text().strip())
    except OSError:
        return code


ROOT = state_root()
CRSS = os.environ.get("CRSS") or shutil.which("crss") or os.path.expanduser("~/.local/bin/crss")   # units run with a short PATH


def installed():
    """True when this code is what the swarm runs: the state directory's current release names that directory, and this file is in it."""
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
    return CODE / name if root is None or pathlib.Path(root) == ROOT else pathlib.Path(root) / name


def json_load(path, default=None):
    """Parsed JSON from a small state file, or default when missing, unreadable or invalid."""
    try: return json.loads(pathlib.Path(path).read_text(errors="replace"))
    except (OSError, ValueError): return default


def json_save(path, data, indent=2, sort_keys=True):
    """Write JSON atomically (tmp beside path, then replace)."""
    p = pathlib.Path(path); tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=indent, sort_keys=sort_keys) + "\n"); tmp.replace(p)
