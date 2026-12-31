"""A Devin cloud sandbox, for where: sandbox briefs of the Devin lane."""
import contextlib, threading

from swarm.boxes import devin as backend
from swarm.core import pools, settings, tools

OFFLOAD, PRIVATE, ENV = False, True, False
_one = threading.Lock()   # one job at a time


def available(): return True
def configured(): return True


def ready(job):
    lane = pools.R["lanes"].get(job.lane) or {}
    return tools.of(lane).own_boxes(lane) == "devin" and job.host.devin_ok(job.lane)


@contextlib.contextmanager
def open(job):
    repo = settings.get("sandbox.host_repo")
    if not repo: raise RuntimeError("sandbox.host_repo is not set: name the repo a Devin sandbox starts from")
    with _one: yield backend.pick(job.host._run.ROOT / "sandboxes.txt", repo, job.fresh)
