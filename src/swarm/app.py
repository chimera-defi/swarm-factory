"""Joins the parts of the swarm: the hooks that core, adapters and landing code call but may not import are set here, on import.
Entry points (cli, ops_loop, fill) import this module first; runner() adds what only the queue runner needs."""
import logging
import functools, importlib, pathlib, subprocess, types

from swarm.adapters import probe
from swarm.addons import lazy
from swarm.boxes import agent37, job, ssh
from swarm.core import config, history, notify, privacy, quota, settings, telemetry, tools
from swarm.core.landing import archive, branch, leaks, ready, resolve, testrun, train
from swarm.core.paths import CODE, ROOT, only_installed, tool

export_guard, land_share = lazy("export_guard"), lazy("land_share")

OPS, FILL, REPORTS = "swarm.ops_loop", "swarm.fill", "swarm.addons.reports"   # loaded on first call: ops_loop and fill import the CLI, which imports this module


def late(module, name):
    """module.name, looked up at each call."""
    return lambda *a, **k: getattr(importlib.import_module(module), name)(*a, **k)


class Routing:
    """What an injected `routing` offers: config, quota, privacy and probe names on one object, each read live from the module that defines it."""
    def __init__(self, *mods):
        self._owner = {name: mod for mod in reversed(mods) for name, value in vars(mod).items()
                       if not isinstance(value, types.ModuleType) and (not callable(value) or getattr(value, "__module__", None) in (mod.__name__, None))}

    def __getattr__(self, name):
        try: return getattr(self.__dict__["_owner"][name], name)
        except KeyError: raise AttributeError(f"routing has no {name!r}") from None


config.PATH = config._INIT_PATH = config._env_path()
privacy.configure(load=lambda: config.load(), path=lambda: config.PATH)
probe.configure(quota=quota, load=lambda: config.load(), lane_held=config.lane_held, db=telemetry.db_path("").name,
                providers=lambda: importlib.import_module(REPORTS))
routing = Routing(config, quota, privacy, probe)

def wire():
    """Set the hooks that lower modules may not import."""
    try: own = settings.path("site.adapters_dir")
    except (OSError, ValueError): own = None   # an unreadable config is reported where it is loaded
    tools.configure(own, pathlib.Path(probe.__file__).parent)
    agent37._notice = notify.run_notice   # box alerts go through the guarded transport

    for mod in (testrun, branch, train, resolve, archive): mod._ROUTING_LOAD = lambda: config.load()
    testrun._A37, testrun._SSH, testrun._JOB = agent37, ssh, job
    testrun._WORKTREE, testrun._LANDED_SKIP, testrun._STALE_BASE = branch._worktree, branch._landed_skip, branch._stale_base
    testrun._SET, testrun._BASE_TID = branch._set, branch._base_tid
    branch._POST_HOOK = lambda *a, **k: notify.post_bus(*a, **k)
    branch._HEADER_KEYS = config.HEADER_KEYS
    leaks._VALUES = lambda cfg, env_text="": export_guard.private_values(cfg, env_text)
    leaks._WHOLE = lambda value, kind="": export_guard.whole(value, kind)
    resolve.REPORT_FILE, resolve._REPORT_NOTE = branch.REPORT_FILE, branch._REPORT_NOTE
    resolve._FORK, resolve._BASE_TID = branch._fork, branch._base_tid
    resolve._PARSE_WHY, resolve._REJECTED = history.parse_why, history.rejected_branches
    resolve._VALIDATE_WHY, resolve._APPEND_DROPPED = history.validate_why, history.append_dropped
    train._ARCHIVE = lambda root, only: archive.hook(root, trains=False, only=only)
    train._DB_PATH = lambda *a: telemetry.db_path(*a)
    ready._TIDY_REAP = train._TIDY_REAP = archive._TIDY_REAP = late(OPS, "tidy_reap")
    def _conflict_rebase(root, repo, br, base, tid, bid, warn, fork, owner):
        if resolve._dropped_landed(root, bid): return
        if subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "-q", f"refs/heads/{br}"], capture_output=True, check=False).returncode: return   # renamed held/* or gone: no rebase to re-queue
        review = "owner" if branch._review_owner(root, tid) else "none"
        resolve._enqueue(root, bid, resolve._rebase_fresh_brief(repo, br, base, warn, fork, owner, review))
    ready._CONFLICT_REBASE = _conflict_rebase
    archive._REPORT_ONLY = lambda *a: config.report_only(*a)
    archive._APPEND_LANDED = lambda *a, **k: branch._append_landed(*a, **k)
    archive._TIDY_CHANGES, archive._TIDY_GATHER = late(OPS, "tidy_changes"), late(OPS, "gather")
    archive._TIDY_READ, archive._TIDY_BUSY = late(OPS, "read"), late(OPS, "tidy_busy")
    class _Chain:
        def sub(self, *a): return land_share.CHAIN.sub(*a)
    archive._CHAIN, archive._REPORT_FILE = _Chain(), branch.REPORT_FILE
    def _tidy_scope_repos(root, R):
        class _Env:
            def __init__(self): self.root = str(root)
            def load_routing(self): return R
            def gq(self, repo, *a):
                import subprocess
                try:
                    r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, timeout=30)
                except Exception:
                    return ""
                return (r.stdout or "").strip() if r.returncode == 0 else ""
        try: return importlib.import_module("swarm.core.clean").tidy_repos(R, env=_Env())
        except Exception: return []
    archive._TIDY_REPOS = _tidy_scope_repos


wire()


def ops_todo(key, text=None):
    try: late(OPS, "todo")(key, text)
    except Exception as exc: logging.getLogger(__name__).debug("ops todo failed: %s", type(exc).__name__)


@functools.cache
def runner():
    """The queue runner with its helpers, wired once per process."""
    feed, media = lazy("feed"), lazy("media")
    from swarm.boxes import hamster, job
    from swarm.core import runner as core
    from swarm.core.landing import proof, restack
    return core.wire(
        done_push=notify, feed=feed, hamster=hamster, land_ready=ready, media_jobs=media, merge_train=train, rebase=restack, recipient=notify,
        routing=routing, sandbox=job, sandbox_a37=agent37, sandbox_ssh=ssh, telemetry=telemetry, lp=proof, sr=history, ops_todo=ops_todo,
        ROUTING=config.PATH, BUS=str(config.site_path("bus") or ""), CODE=CODE, CRSS=settings.session_cli(), ROOT=ROOT, only_installed=only_installed, tool=tool)
