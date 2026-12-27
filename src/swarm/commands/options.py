"""Argument helpers and brief option text shared by the swarm command registry."""
import re

from swarm.core import brief as _brief, config as _config

KEYS = set(_config.HEADER_KEYS)
MAX_BRIEF = _brief.MAX_BRIEF

TEMPLATE = """Brief format (copy, save as <id>.md, check with `swarm lint-brief F && swarm add F`):

cwd: /absolute/path/to/repo
lane: any
One change in this repo, under about 20 minutes: what to do, the one narrow test to run, and what to leave behind (a commit on your branch, or the named report file).
Name the source that defines the behaviour, every affected field or surface, and what must stay unchanged. The check command must exercise every named case, plus the repo's own required commands (leak check, dry run, smoke).

Lines 1 and 2 are always cwd: then lane: (any, or a lane name). Optional lines go directly under lane:
tier: 0|1|2, priority: INT (default 5, higher first), by: NAME (who asked), where: host (only when a box cannot do it: a box gets the repo and every branch the brief names; say why in host_why:, else the pin may be dropped)|sandbox|sandbox-or-local, run:, collect:, paths:, model:, parallel: yes, frame: none|NAME, campaign: ID
check: CMD (must exit 0 before ok), output: PATH (an ok job must leave it), review: none|owner (no auto rv; owner keeps it for its owner), worktree: NAME, branch: NAME, session: NAME (interactive crss session)
after: ID[,ID] (start only once those jobs ended ok); rv-* briefs: repo: DIR and commit: SHA (reviewed there if the cwd worktree is gone)
No new docs, no review briefs (rv-* only for a branch about to merge), few tests, verify the real thing end to end."""

OPTIONAL = re.compile(r"(?:" + "|".join(sorted(_config.OPTIONAL_KEYS)) + r"):")

FLAG = lambda **kw: {"action": "store_true", **kw}
INT = lambda d, **kw: {"type": int, "default": d, **kw}


def arg(p, spec):
    """Add one argument to parser/subparser p from the compact command-table spec."""
    if isinstance(spec, str):
        if spec.startswith("--") and spec.endswith("!"): p.add_argument(spec[:-1], action="store_true")
        elif not spec.startswith("-") and spec[-1] in "*+?": p.add_argument(spec[:-1], nargs=spec[-1])
        else: p.add_argument(spec)
    else:
        name, kw = spec; p.add_argument(name, **kw)
