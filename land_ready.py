#!/usr/bin/env python3
"""Branch readiness and the land candidate live in swarm.core.landing.ready; this flat module forwards to it and
keeps what the package may not import: the bus post and ops_loop's worktree reaper."""
import pathlib, subprocess, sys
import swarm_paths  # noqa: F401  (swarm_paths puts src/swarm on sys.path)
from swarm.core import notify as recipient
from swarm.core import config as _config, flat as _flat
from swarm.core.landing import ready as _ready

def _tidy_reap(*a, **k):
    import ops_loop
    return ops_loop.tidy_reap(*a, **k)

_ready._TIDY_REAP = _tidy_reap
_flat.forward(globals(), _ready)

BUS = _config.site_path("bus")   # the message-bus CLI; None posts nothing
def post_bus(summary, key, to="", sender=""):
    if not BUS: return False
    to, sender = recipient.bus_recipient(to or _config.site("coordinator")), sender or _config.site("status")
    try:
        r = recipient.run_notice([sys.executable, str(BUS), "post", "--idempotency-key", key, "--sender", sender, "--recipient", to, "--kind", "report", "--summary", summary], strict=True, cwd=BUS.parents[1], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r if r.returncode == 0 else False

if __name__ == "__main__":
    import routing
    for r in _ready.rows(_ready.listed_repos(routing.load().get("landing", {}), _ready.ROOT)): print("\t".join(r[:7]))
