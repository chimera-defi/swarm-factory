"""Your own server over SSH (sandbox.ssh): one leased user per job."""
import contextlib

from swarm.boxes import mirror, ssh as backend
from swarm.core import pools

PRIVATE = True   # ready() refuses what may not go there


def available(): return backend.available()
def slot_free(): return backend.slot_free()
def take(): return backend.take_slot()
def give(): backend.release_slot()


def ready(job): return job.host.ssh_may(job.lane, job.task, job.tree)
def delete(did): return backend.delete(did)


@contextlib.contextmanager
def open(job):
    did = backend.create(job.task["id"], env=job.env, mirror=mirror.lane_may(job.lane), **({"login": job.login} if job.login else {}), stop=lambda: pools.STOPPING[0])
    job.host.SSH_DIDS.add(did)
    try: yield did
    finally: backend.cleanup(did)   # per-job dirs are always removed from the shared box
