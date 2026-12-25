"""Where the swarm's code is (CODE) and where its state is (ROOT): queue/, STATUS.tsv, telemetry.db, logs.
The same directory in a plain checkout. A release made by `swarm deploy` (swarm.core.release) carries a STATE_ROOT file naming the state directory; SWARM_ROOT overrides both."""
import os, pathlib, shutil, sys

CODE = pathlib.Path(__file__).resolve().parent
if (_src := str(CODE / "src")) not in sys.path and (CODE / "src").is_dir():
    sys.path.insert(0, _src)
if os.environ.get("SWARM_TEST") or os.path.basename(sys.argv[0]).startswith("test_") or "pytest" in sys.modules:
    sys.path.append(str(CODE / "tests"))
    try: import testguard; testguard.install()
    except ModuleNotFoundError: pass   # a test copied only some files


def state_root(code=CODE):
    if env := os.environ.get("SWARM_ROOT"): return pathlib.Path(env).resolve()
    try: return pathlib.Path((code / "STATE_ROOT").read_text().strip())
    except OSError: return code


ROOT = state_root()
CRSS = os.environ.get("CRSS") or shutil.which("crss") or os.path.expanduser("~/.local/bin/crss")   # units run with a short PATH


def installed():
    """True when this code is what the swarm runs: the state directory's current release names that directory, and this file is in it."""
    try: named = pathlib.Path((ROOT / "current" / "STATE_ROOT").read_text().strip()).resolve()
    except OSError: return False
    return named == ROOT.resolve() and (CODE == named or CODE.parent == named / "releases")


def only_installed(what):
    """Entry points that act (start jobs, send, restart, merge, remove) call this first: a worktree or scratch copy stops here.
    SWARM_COPY_ACTS=1 is for a test whose commands are all fakes."""
    if installed() or os.environ.get("SWARM_COPY_ACTS") == "1": return
    raise SystemExit(f"{what}: {CODE} is a copy, not the installed swarm of {ROOT}: nothing done")


def tool(name, root=None):
    """Path of one of our own scripts. Another root (a test's temp dir) gets its own path even when nothing is there: never our script on our state."""
    return CODE / name if root is None or pathlib.Path(root) == ROOT else pathlib.Path(root) / name
