"""Loaded by swarm_paths when a test runs: the test, and the scripts it starts, see an idle host without a network.
A host tool the test did not fake (crss, systemctl, ...) is a stub, another machine refuses the connection.
A write in the live swarm, the ledger around it, ~/.config/crss or on the bus is stopped, and the test process ends red even when the code under test swallowed the error."""
import atexit, json, os, pathlib, shutil, sys, tempfile

CODE = pathlib.Path(__file__).resolve().parents[1]
HITS = []


def live_root():
    """The installed swarm of this checkout: its main worktree when a release is current there, else None."""
    git = CODE / ".git"
    try: top = CODE if git.is_dir() else pathlib.Path(git.read_text().split("gitdir:", 1)[1].strip()).parents[2]
    except (OSError, IndexError): return None
    return str(top) if (top / "current" / "STATE_ROOT").exists() else None


LIVE = live_root()
CONFIG = os.path.realpath(os.path.expanduser("~/.config/crss"))
def own_tools():
    """Names of the commands this machine's config runs, and of its bus command."""
    try: site = json.loads(pathlib.Path(CONFIG, "routing.json").read_text())["site"]
    except (OSError, ValueError, KeyError): return set(), ""
    commands = [site.get("notify_cmd"), [site.get("session_cli")], *(site.get("passthrough") or {}).values()]
    return {os.path.basename(str(c[0])) for c in commands if c and c[0]}, os.path.basename(str(site.get("bus") or ""))


OWN, BUS_CLI = own_tools()
HOST_TOOLS = {"crss", "systemctl", "systemd-run", "opencode", "claude", "codex", "devin", "gh"} | OWN
TMP = tuple({os.path.realpath(tempfile.gettempdir()), "/tmp"})
WRITES = {"os.remove": ((0, 1),), "os.rename": ((0, 2), (1, 3)), "os.mkdir": ((0, 2),), "os.rmdir": ((0, 1),), "os.truncate": ((0, None),), "shutil.rmtree": ((0, None),)}   # event -> (path, its dir_fd) argument positions


def under(path, top): return bool(top) and (path == top or path.startswith(top + os.sep))


def at(path, fd):
    """rmtree names a file by its directory's descriptor, not by the working directory."""
    return os.path.join(os.readlink(f"/proc/self/fd/{fd}"), os.fsdecode(path)) if isinstance(fd, int) and fd >= 0 and isinstance(path, (str, bytes, os.PathLike)) else path


def protected(path):
    if not isinstance(path, (str, bytes, os.PathLike)): return False
    p = os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(os.fsdecode(path)))), os.path.basename(os.fsdecode(path)))
    if any(under(p, t) for t in TMP) or "__pycache__" in p or ".pytest_cache" in p: return False
    if under(p, str(CODE)) and str(CODE) != LIVE: return False   # a worktree may write in itself
    return under(p, LIVE and os.path.dirname(LIVE)) or under(p, CONFIG)


def real_tool(exe, env):
    exe = os.fsdecode(exe)
    if os.path.basename(exe) not in HOST_TOOLS: return False
    found = exe if os.sep in exe else shutil.which(exe, path=(env or os.environ).get("PATH"))
    return bool(found) and os.path.exists(found) and not any(under(os.path.realpath(found), t) for t in TMP)


def real_bus(argv, cwd):
    """The command line runs the host's bus CLI, not a test's fake of it."""
    if not BUS_CLI: return False
    words = [argv] if isinstance(argv, (str, bytes)) else argv or ()
    paths = [os.path.realpath(os.path.join(cwd or ".", os.fsdecode(w))) for w in words if isinstance(w, (str, bytes, os.PathLike)) and os.fsdecode(w).endswith(BUS_CLI)]
    return any(os.path.exists(p) and not any(under(p, t) for t in TMP) for p in paths)


def hook(event, args):
    if event == "open":
        path, _, flags = args
        paths = [path] if (flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) else []
    elif event in WRITES: paths = [at(args[i], None if j is None or j >= len(args) else args[j]) for i, j in WRITES[event]]
    elif event == "sqlite3.connect":
        db = os.fsdecode(args[0]) if isinstance(args[0], (str, bytes, os.PathLike)) else ""
        paths = [] if "mode=ro" in db or not db or db.startswith(":") else [db.removeprefix("file:").split("?", 1)[0]]
    elif event == "subprocess.Popen":
        if real_tool(args[0], args[3]) or real_bus(args[1], args[2]): raise FileNotFoundError(2, "testguard: a host tool this test did not fake", os.fsdecode(args[0]))
        return
    elif event == "socket.connect":
        host = str(args[1][0]) if isinstance(args[1], tuple) else "localhost"
        if not host.startswith("127.") and host not in ("::1", "localhost", "0.0.0.0"): raise ConnectionRefusedError(111, f"testguard: no network in a test ({host})")
        return
    else: return
    for p in paths:
        if protected(p):
            HITS.append(f"{event} {p} {os.environ.get('PYTEST_CURRENT_TEST', '')}".rstrip())
            raise PermissionError(1, "testguard: a test may not write in the live swarm", os.fsdecode(p))


def finish():
    if not HITS: return
    print("testguard: stopped " + "; ".join(sorted(set(HITS))), file=sys.stderr)
    sys.stdout.flush(); sys.stderr.flush(); os._exit(97)


def stubs():
    """Host tools a test did not fake answer like an idle host: no sessions, unit not running."""
    d = pathlib.Path(tempfile.mkdtemp(prefix="testguard-"))
    f = d / "host-tool"; f.write_text('#!/bin/sh\ncase "$(basename "$0") $*" in\n  "crss ls"*) echo "[]";;\n  "systemd-run "*--scope*) while :; do case "$1" in --unit|-p) shift 2;; -*) shift;; *) exec "$@";; esac; done;;\n  *) exit 3;;\nesac\n'); f.chmod(0o755)
    for t in HOST_TOOLS: (d / t).symlink_to(f)
    dirs = os.environ.get("PATH", "").split(os.pathsep); own = [x for x in dirs if any(under(os.path.realpath(x), t) for t in TMP)]
    os.environ["PATH"] = os.pathsep.join([*own, str(d), *(x for x in dirs if x not in own)])   # the test's own fakes stay first
    atexit.register(shutil.rmtree, d, True)


def install():
    if getattr(sys, "_swarm_testguard", False): return   # a stack fixture imports this module again; an audit hook cannot be removed
    sys._swarm_testguard = True
    if not os.environ.get("SWARM_TEST"): os.environ["SWARM_TEST"] = "1"; atexit.register(finish); stubs()   # scripts the test starts inherit both
    else: atexit.register(finish)
    sys.addaudithook(hook)
