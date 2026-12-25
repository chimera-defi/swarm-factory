"""Helpers shared by tests/test_e2e_retry.py: queue briefs, fake lane commands, one worker pass.

Hermetic: temp dirs only, fake executables first on PATH (conftest.FakeBin), no network or live state.
"""
import os
import pathlib
import time

from conftest import point_root


def boot(stack, fake_bin):
    """Point a fresh module set at the stack root and install runner fakes.

    Returns (root, run). Use a fresh stack per scenario: worker() reads module globals (tried, paused,
    provider_retries) that a previous scenario would otherwise leave behind.
    """
    root = stack.root
    run = stack.load("run")
    point_root(root, run)
    fake_bin.add_runner_fakes()
    return root, run


def put_brief(queue, name, cwd, body, extra="", age=60):
    """Write one queue/<name>.md brief, aged past take()'s 5 s freshness gate."""
    f = pathlib.Path(queue) / f"{name}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{extra}{body}\n")
    os.utime(f, (time.time() - age,) * 2)
    return f


def fake_opencode(fake_bin, body):
    """Fake `opencode`: run `body` in the job's cwd; touch $SWARM_ROOT/STOP on exit (trap, so `exit N` still stops) so worker() ends after one job."""
    return fake_bin.add("opencode", "trap 'touch \"$SWARM_ROOT/STOP\"' EXIT\n" + body.rstrip("\n") + "\n")


def worker_once(run, root, lane):
    """Run exactly one worker pass: clear STOP first, so the lane takes and finishes one queued brief."""
    (pathlib.Path(root) / "STOP").unlink(missing_ok=True)
    run.worker(lane)


def status_rows(run):
    """STATUS.tsv split into tab cells (empty list when missing)."""
    try:
        text = (pathlib.Path(run.ROOT) / "STATUS.tsv").read_text()
    except OSError:
        return []
    return [l.split("\t") for l in text.splitlines()]


def rows_for(run, tid):
    """Every STATUS row whose job id is tid or a -cont/-retry/-rq descendant of tid."""
    base = run.base(tid)
    return [c for c in status_rows(run) if len(c) > 3 and run.base(c[2]) == base]


def states(run, tid):
    return [c[3] for c in rows_for(run, tid)]
