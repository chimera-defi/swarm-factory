"""Agent37 cloud boxes: pooled, billed by the hour, and found again after a restart."""
import contextlib, time

from swarm.boxes import agent37 as backend
from swarm.core import pools

PRIVATE = SURVIVES_RESTART = BUILTIN = KEY_ENV = True


def available(): return backend.available()
def configured(): return bool(backend.key())
def open_ok(): return backend.available() and time.time() >= pools.paused.get("agent37", 0)
def why(): return backend.HALT[0] or "no key or low balance"
def delete(did): return backend.delete(did)


def ready(job): return backend.available() and time.time() >= pools.paused.get("agent37", 0)


@contextlib.contextmanager
def open(job):
    host, task, tree, att = job.host, job.task, job.tree, job.attach; tid = task["id"]
    with host.A37_SLOTS.hold(host.box_urgent(task), bool(att and att.pop("slot", None))):
        if att:
            did, t0, reused, btype = att["did"], att["t0"], False, "vm"
            if att.get("setup"): job.on_start = lambda st: host._save_box(job.lane, task, did, t0, st)
        else:
            btype = backend.box_type(tid, task.get("brief", ""), task["opts"].get("run"), tree[1]); t0 = time.time(); reused = (not job.fresh) and bool(backend.POOL)
            did = backend.create(tid, fresh=job.fresh or bool(job.env), env=job.env, btype=btype, repo=backend.repo_key(tree[1]),
                                 private=not host._run.public_brief(tree[1], task.get("brief", ""), task["opts"], tid), public_only=bool(pools.LANES[job.lane][2]), tree=tree[1])
            reused = reused and backend.USES.get(did, 1) > 1
            host._save_box_setup(job.lane, task, did, t0)
            job.on_start = lambda st: host._save_box(job.lane, task, did, t0, st)
        try:
            yield did
            host._run.sandbox_a37.watch(tid, time.time() - t0, reused, getattr(backend, "last_boot", 0), None, backend.BTYPE.get(did, btype))
        except BaseException:
            if not host._left_running(tid): host._drop_box(tid, did, True)
            raise
        job.left = host._left_running(tid)
        if not job.left: job.after = lambda: host._drop_box(tid, did, delete=bool(job.env))   # once the result is in
