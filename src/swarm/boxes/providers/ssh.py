"""Your own server over SSH (sandbox.ssh): one leased user per job."""
import contextlib, time

from swarm.boxes import mirror, ssh as backend
from swarm.core import pools

PRIVATE = True   # ready() refuses what may not go there
SURVIVES_RESTART = True   # open() records the lease, so the next runner takes the job over
FLAT = BUILTIN = True


def available(): return backend.available()
def configured(): return bool(backend.host())
def open_ok(): return backend.available()
def why(): return backend.cached_down() or ""
def slot_free(): return backend.slot_free()
def take(): return backend.reserve_start()
def give(): backend.release_slot()
def resume_take(): return backend.take_slot()
def resume_give(): backend.release_slot()


def ready(job):
    may = job.host.ssh_may(job.lane, job.task, job.tree)
    if may: return True
    return bool(backend.takes_new_job() and job.host.ssh_may(job.lane, job.task, job.tree, open_ok=True))
def delete(did): return backend.delete(did)


@contextlib.contextmanager
def open(job):
    host, task, att = job.host, job.task, job.attach; tid = task["id"]
    if att:
        did = att["did"]; t0 = att.get("t0") or time.time()   # the restarted runner takes the lease over, not a new one
        if att.get("setup"): job.on_start = lambda st: host._save_box(job.lane, task, did, t0, st, "ssh")
    else:
        did = backend.create(job.task["id"], env=job.env, mirror=mirror.lane_may(job.lane), **({"login": job.login} if job.login else {}), stop=lambda: pools.STOPPING[0])
        t0 = time.time()
        host._save_box_setup(job.lane, task, did, t0, "ssh")
        job.on_start = lambda st: host._save_box(job.lane, task, did, t0, st, "ssh")
    job.host.SSH_DIDS.add(did)
    left = False
    try:
        yield did
    except BaseException:
        left = host._left_running(tid)
        if not left: backend.delete(did)
        raise
    else:
        left = host._left_running(tid)
    finally:
        if not left:
            backend.cleanup(did)   # per-job dirs are always removed from the shared box
            host._box_file(tid).unlink(missing_ok=True)   # a kept record would be taken over again at the next start
    job.left = left