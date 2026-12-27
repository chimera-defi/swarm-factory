"""Landing-path helpers shared by tests/test_e2e_land.py.

Only temp dirs, a fixed routing.json and fake executables (see conftest.FakeBin): no network, no live
state, no real crss/bus/systemctl/notify. Each helper drives the real modules the landing path uses.
"""
import contextlib
import io
import os
import pathlib
import sys
import time
import types

from conftest import commit, git, mkrepo, point_root  # re-exported for the tests

LANE = "plain"

# the fake lane command: commit one file in its own worktree and exit 0, so run.run/receipt see real work
FAKE_LANE = (
    'printf "feature\\n" > feat.py\n'
    'git add -A\n'
    'git -c user.name=t -c user.email=t@t commit -qm "add feature"\n'
    'echo ok\n'
)


def put_brief(queue, name, cwd, body, extra="", age=120):
    """One queued brief with the header shape run.take expects, aged past the 5 s take gate."""
    f = pathlib.Path(queue) / f"{name}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{extra}{body}\n")
    os.utime(f, (time.time() - age,) * 2)
    return f


def land_cfg(repo, tests="true"):
    """landing cfg for merge_train.run_tick: this repo is merged locally and tested with `tests`."""
    return {"auto": [str(repo)], "tests": {pathlib.Path(repo).name: tests}}


def make_branch(repo, tid, edits, base="main"):
    """lane/<tid>-swarm with one commit of `edits` [(path, text)], back on base."""
    g = lambda *a: git(repo, *a)
    g("checkout", "-q", "-b", f"lane/{tid}-swarm", base)
    for f, txt in edits:
        (pathlib.Path(repo) / f).parent.mkdir(parents=True, exist_ok=True)
        (pathlib.Path(repo) / f).write_text(txt)
        g("add", f)
    g("commit", "-qm", f"work {tid}")
    g("checkout", "-q", base)
    return f"lane/{tid}-swarm"


def add_worktree(root, repo, tid, branch=None):
    """work/<tid> checked out on the lane branch, the shape land_ready.rows lists."""
    wt = pathlib.Path(root) / "work" / tid
    git(repo, "worktree", "add", "-q", str(wt), branch or f"lane/{tid}-swarm")
    return wt


def ready(root, tid, verdict="land", lane=LANE, status=True):
    """A review log (out/rv-<tid>.<lane>.log) and its reviewed STATUS row, the shape land_ready.verdict reads."""
    out = pathlib.Path(root) / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"rv-{tid}.{lane}.log").write_text(f"VERDICT: {verdict}\n")
    if status:
        with open(pathlib.Path(root) / "STATUS.tsv", "a") as fh:
            fh.write(f"{time.strftime('%H:%MZ', time.gmtime())}\t{lane}\trv-{tid}\treviewed\t{verdict}\n")
    return out / f"rv-{tid}.{lane}.log"


def status_rows(root):
    p = pathlib.Path(root) / "STATUS.tsv"
    return [l.split("\t") for l in p.read_text().splitlines() if l]


def row_for(root, tid):
    for r in reversed(status_rows(root)):
        if len(r) > 3 and r[2] == tid:
            return r
    return None


def train_state(root, branch):
    import json
    try:
        return json.loads((pathlib.Path(root) / "train.json").read_text())["branches"].get(branch, {})
    except (OSError, ValueError, KeyError):
        return {}


def rv_briefs(root):
    return sorted(p.name for p in (pathlib.Path(root) / "queue").glob("rv-*.md"))


def res_briefs(root):
    return sorted(p.name for p in (pathlib.Path(root) / "queue").glob("res-*.md"))


def swarm_land(repo, branch, test, root, sleep=lambda s: time.sleep(0.01)):
    import importlib.machinery
    import importlib.util

    if not hasattr(swarm_land, "mod"):
        from conftest import REPO
        ld = importlib.machinery.SourceFileLoader("swarm_land_test", str(REPO / "scripts/swarm-land"))
        swarm_land.mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_land_test", ld))
        ld.exec_module(swarm_land.mod)
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try: rc = swarm_land.mod.main([str(repo), branch, "--test", test, "--root", str(root)], sleep=sleep)
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
            if not isinstance(e.code, int) and e.code: print(e.code, file=sys.stderr)
    return types.SimpleNamespace(returncode=rc, stdout=stdout.getvalue(), stderr=stderr.getvalue())
