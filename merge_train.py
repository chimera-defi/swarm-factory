#!/usr/bin/env python3
"""Merge train: rebase READY lane branches onto main in work/train-<repo>, test them, merge auto repos --no-ff, or list owner PR. Safety: refused on tracked dirty overlap or stale-base deletions, main re-checked before merge, never reset --hard or push.
The pass lives in swarm.core.landing (train, branch, testrun, resolve); here are its entry points and what the package may not import."""
import fcntl, importlib, pathlib, sys, time
from swarm_paths import CODE, ROOT, only_installed
sys.path.insert(0, str(CODE))
from swarm.core import notify as recipient
import land_ready, routing, sandbox_ssh  # noqa: F401  (land_ready and sandbox: tests patch them here)
from swarm.boxes import agent37 as sandbox_a37, job as sandbox  # noqa: F401
from swarm.core import flat as _flat, history as _history
from swarm.core.landing import branch as _branch, resolve as _resolve, testcmd as _testcmd, testrun as _testrun, train as _train
sandbox_a37._notice = recipient.run_notice   # box jobs run by the train alert through the guarded transport

def run_tick(root=None, cfg=None, now=None, dry=False, only_repo=None, only_branch=None, wait=0):
    root = pathlib.Path(root or ROOT)
    if dry:
        return "dry: unchanged"
    with open(root / ".train.lock", "w") as lock:   # the kernel drops it when the process dies
        deadline = time.monotonic() + max(0, float(wait or 0))
        while True:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
            except OSError:
                if time.monotonic() >= deadline: return "train: skipped, another pass is running"
                time.sleep(0.25)
        return _tick(root, cfg, now, only_repo, only_branch)

def _tick(root, cfg, now, only_repo=None, only_branch=None):
    return _train.run_pass(root, cfg, now, only_repo, only_branch)

def _hook(module, name):
    """Resolve module.name at call time, so a monkeypatched flat module still shows through (as archive_land does)."""
    return lambda *a, **k: getattr(importlib.import_module(module), name)(*a, **k)

# What the moved landing code may not import itself: the flat helpers, and the train's own worktree/landed/stale helpers.
_testrun._ROUTING_LOAD = _branch._ROUTING_LOAD = _train._ROUTING_LOAD = _resolve._ROUTING_LOAD = _hook("routing", "load")
_testrun._ROUTING_PATH, _testrun._A37, _testrun._SSH = routing.PATH, sandbox_a37, sandbox_ssh
_testrun._WORKTREE, _testrun._LANDED_SKIP, _testrun._STALE_BASE = _branch._worktree, _branch._landed_skip, _branch._stale_base
_testrun._SET, _testrun._BASE_TID = _branch._set, _branch._base_tid
_branch._POST_HOOK = _hook("land_ready", "post_bus")
_branch._HEADER_KEYS = HEADER_KEYS = routing.HEADER_KEYS
_resolve.REPORT_FILE, _resolve._REPORT_NOTE = _branch.REPORT_FILE, _branch._REPORT_NOTE
_resolve._FORK, _resolve._BASE_TID = _branch._fork, _branch._base_tid
_resolve._PARSE_WHY, _resolve._REJECTED = _history.parse_why, _history.rejected_branches
_resolve._VALIDATE_WHY, _resolve._APPEND_DROPPED = _history.validate_why, _history.append_dropped
_train._ARCHIVE = lambda root, only: importlib.import_module("archive_land").hook(root, trains=False, only=only)
_train._TIDY_REAP, _train._DB_PATH = _hook("ops_loop", "tidy_reap"), _hook("swarm.core.telemetry", "db_path")
_flat.forward(globals(), _testcmd, _testrun, _resolve, _branch, _train)

if __name__ == "__main__":
    only_installed("merge_train.py")
    print(run_tick())
