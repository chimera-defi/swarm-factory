"""swarm cancel in every state and `swarm add --replace`: a queued brief drops, a running host job is signalled, a job in its
first seconds or on a box is ended by the runner from its live/ID.cancel marker, a finished job is left alone; --replace lints
then cancels then queues. Hermetic: fixture routing, a fake host scope and a fake box. No real job, box or provider is touched."""
import argparse, contextlib, importlib.machinery, importlib.util, io, os, pathlib, shutil, signal, subprocess, tempfile, threading, time

import pytest

from conftest import REPO, lane, point_root
from swarm.boxes import agent37 as sandbox_a37
from swarm.core import brief as B

run = None
_roots, _states, _threads = [], [], []


def _kill_group(pid, sig=signal.SIGKILL):
    try: os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        try: os.kill(pid, sig)
        except (ProcessLookupError, PermissionError): pass


def _kill_recorded(state):
    for f in pathlib.Path(state).glob("*.pid"):
        try: pid = int(f.read_text().strip())
        except (OSError, ValueError): continue
        _kill_group(pid)
        end = time.time() + 10
        while time.time() < end and pathlib.Path(f"/proc/{pid}").exists(): time.sleep(0.05)


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    for state in _states: _kill_recorded(state)
    for th in _threads:
        if th.is_alive(): th.join(15)
    for r in _roots: shutil.rmtree(r, ignore_errors=True)
    _roots.clear(); _states.clear(); _threads.clear()


@pytest.fixture(autouse=True)
def _runner(swarm_stack):
    """A fresh runner on a test routing file for every test."""
    global run
    st = swarm_stack({"free": lane(cap=1), "bx": lane(model="opencode/fake-model", gateway="zen", cap=1)})
    run = st.load("run")


def load_swarm(root):
    ld = importlib.machinery.SourceFileLoader("swarm", str(REPO / "src/swarm/cli.py"))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm", ld)); ld.exec_module(m)
    m.ROOT = root
    return m


def new_root():
    r = pathlib.Path(tempfile.mkdtemp(prefix="cancel-"))
    _roots.append(r)
    for d in ("queue", "taken", "done", "out", "work", "live"):
        (r / d).mkdir()
    (r / "STATUS.tsv").write_text("")
    return r


def git_repo(r):
    repo = r / "repo"; repo.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                  check=True, capture_output=True, text=True).stdout.strip()
    g("init", "-q", "-b", "main"); (repo / "a.txt").write_text("base\n"); g("add", "-A"); g("commit", "-qm", "base")
    return repo


def set_root(r):
    point_root(r, run, run._execute, run._worker)
    return load_swarm(r)


def rows(r):
    return [l.split("\t") for l in (r / "STATUS.tsv").read_text().splitlines()]


def fake_systemd(bin_dir, kill=True):
    """A host scope: systemd-run records the unit's pid and execs the job; systemctl kill SIGTERMs that pid (or reports it unloaded)."""
    bin_dir.mkdir(exist_ok=True)
    srun = bin_dir / "systemd-run"
    srun.write_text("""#!/usr/bin/env python3
import os, pathlib, sys
args = sys.argv[1:]
unit = args[args.index('--unit') + 1]
pathlib.Path(os.environ['FAKE_STATE'], unit + '.pid').write_text(str(os.getpid()))
while args:
    if args[0] in ('--user', '--scope', '-q'): args = args[1:]
    elif args[0] in ('--unit', '-p'): args = args[2:]
    else: break
os.execvpe(args[0], args, os.environ)
""")
    srun.chmod(0o755)
    ctl = bin_dir / "systemctl"
    ctl.write_text("""#!/usr/bin/env python3
import json, os, pathlib, signal, sys
args = sys.argv[1:]
state = pathlib.Path(os.environ['FAKE_STATE'])
with open(state / 'systemctl.log', 'a') as fh: fh.write(json.dumps(args) + '\\n')
if 'kill' in args and %s:
    unit = args[-1].removesuffix('.scope')
    pid = int((state / (unit + '.pid')).read_text())
    try: os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try: os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError): pass
""" % ("True" if kill else "False"))
    ctl.chmod(0o755)
    return bin_dir


def test_queued_cancel():
    r = new_root(); repo = r / "repo"; repo.mkdir(); sw = set_root(r)
    (r / "queue" / "qc1.md").write_text(f"cwd: {repo}\nlane: free\nDo the thing and run the narrow test.\n")
    sw.cmd_cancel(argparse.Namespace(id="qc1", why="operator: changed plan"))
    assert (r / "done" / "qc1.md").exists() and not (r / "queue" / "qc1.md").exists()
    dropped = [x for x in rows(r) if len(x) > 3 and x[2] == "qc1" and x[3] == "dropped"]
    assert len(dropped) == 1, rows(r)
    (r / "done" / "fc3.md").write_text(f"cwd: {repo}\nlane: free\nAlready done.\n")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        sw.cmd_cancel(argparse.Namespace(id="fc3", why="operator: stale"))
    assert "already finished" in buf.getvalue(), buf.getvalue()


def test_first_seconds_cancel():
    r = new_root(); repo = r / "repo"; repo.mkdir(); sw = set_root(r)
    (r / "taken" / "jc2.md").write_text(f"cwd: {repo}\nlane: free\nDo the thing and run the narrow test.\n")
    fake = fake_systemd(r / "bin", kill=False)
    old = os.environ["PATH"]; os.environ["PATH"] = str(fake) + ":" + old
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            sw.cmd_cancel(argparse.Namespace(id="jc2", why="wrong brief"))
        assert "stopping jc2" in buf.getvalue(), buf.getvalue()
        assert (r / "live" / "jc2.cancel").exists(), "the marker must stay for the runner"
        assert (r / "taken" / "jc2.md").exists(), "the runner moves the brief, not cancel"
    finally:
        os.environ["PATH"] = old
    run.recover_taken()   # the runner restarting between the marker and the stop
    assert (r / "done" / "jc2.md").exists() and not (r / "live" / "jc2.cancel").exists()
    stopped = [x for x in rows(r) if len(x) > 4 and x[2] == "jc2" and x[3] == "stopped"]
    assert len(stopped) == 1 and stopped[0][4] == "cancelled: wrong brief", rows(r)
    # the service stops while a cancel is pending: the job ends, it is not queued again
    f = r / "taken" / "jc4.md"; f.write_text(f"cwd: {repo}\nlane: free\nDo the thing.\n")
    (r / "live" / "jc4.cancel").write_text("changed my mind\n")
    run.stop_job("free", {"id": "jc4", "file": f, "brief": "Do the thing.\n", "opts": {}}, None)
    assert (r / "done" / "jc4.md").exists() and not list((r / "queue").glob("jc4*")) and not (r / "live" / "jc4.cancel").exists()


def test_add_replace():
    r = new_root(); repo = r / "repo"; repo.mkdir(); sw = set_root(r)
    (r / "queue" / "old1.md").write_text(f"cwd: {repo}\nlane: free\nThe old task, now wrong.\n")
    good = r / "new1.md"; good.write_text(f"cwd: {repo}\nlane: free\nThe right task; run the narrow test.\n")
    sw.cmd_add(argparse.Namespace(file=str(good), id="new1", repo=None, task=None, lane=None, where=None,
                                  run=None, model=None, by=None, replace="old1"))
    assert (r / "queue" / "new1.md").exists(), "the replacement is queued"
    assert (r / "done" / "old1.md").exists() and not (r / "queue" / "old1.md").exists(), "the old job is cancelled"
    (r / "queue" / "old2.md").write_text(f"cwd: {repo}\nlane: free\nAnother old task.\n")
    bad = r / "new2.md"; bad.write_text("lane: free\nNo cwd line, so the lint fails.\n")
    try:
        sw.cmd_add(argparse.Namespace(file=str(bad), id="new2", repo=None, task=None, lane=None, where=None,
                                      run=None, model=None, by=None, replace="old2"))
        raise AssertionError("a bad brief must be rejected")
    except SystemExit:
        pass
    assert not (r / "queue" / "new2.md").exists()
    assert (r / "queue" / "old2.md").exists(), "a failed lint must not cancel the old job"
    third = r / "new3.md"; third.write_text(f"cwd: {repo}\nlane: free\nA third task; run the narrow test.\n")
    sw.cmd_add(argparse.Namespace(file=str(third), id="new3", repo=None, task=None, lane=None, where=None,
                                  run=None, model=None, by=None, replace="no-such-job"))
    assert (r / "queue" / "new3.md").exists(), "an old job that is already gone must not cost the new brief"


def test_add_prints_who_will_wake_it_or_why_not(monkeypatch, capsys):
    r = new_root(); repo = r / "repo"; repo.mkdir(); sw = set_root(r)
    from swarm.core import notify as recipient
    reg = r / "owners.json"; reg.write_text('{"mailboxes": []}')
    monkeypatch.setattr(recipient, "REGISTRY", reg)
    monkeypatch.setattr(recipient, "_cache", (None, None))
    monkeypatch.setattr(recipient, "live_sessions", lambda ttl=30: frozenset({"live-1"}))
    monkeypatch.setattr(sw, "pane_session", lambda: "")
    for k in ("CRSS_SESSION", "CRSS_SESSION_NAME", "TMUX"):
        monkeypatch.delenv(k, raising=False)
    good = r / "wake1.md"; good.write_text(f"cwd: {repo}\nlane: free\nThe task; run the narrow test.\n")
    monkeypatch.setenv("BUS_SENDER", "mux_live-1")
    sw.cmd_add(argparse.Namespace(file=str(good), id="wake1", repo=None, task=None, lane=None, where=None, run=None, model=None, by=None, replace=None))
    assert "you will be woken: live-1" in capsys.readouterr().out
    assert "by: mux_live-1" in (r / "queue" / "wake1.md").read_text()
    monkeypatch.delenv("BUS_SENDER")
    other = r / "wake2.md"; other.write_text(f"cwd: {repo}\nlane: free\nAnother task; run the narrow test.\n")
    sw.cmd_add(argparse.Namespace(file=str(other), id="wake2", repo=None, task=None, lane=None, where=None, run=None, model=None, by=None, replace=None))
    out = capsys.readouterr().out
    assert "no wake:" not in out, "no wake line on an install with no bus or session tool"
    monkeypatch.setattr(recipient.settings, "session_cli", lambda: "/usr/bin/crss")
    third = r / "wake3.md"; third.write_text(f"cwd: {repo}\nlane: free\nA third task; run the narrow test.\n")
    sw.cmd_add(argparse.Namespace(file=str(third), id="wake3", repo=None, task=None, lane=None, where=None, run=None, model=None, by=None, replace=None))
    out = capsys.readouterr().out
    assert "no wake:" in out and "no asking session" in out, out


def test_cancel_ends_a_session_job(monkeypatch):
    """A session job has no process or box to kill: the runner reaps its crss session and queues no continuation."""
    r = new_root(); repo = git_repo(r); set_root(r)
    reaped = r / "reaped"; crss = r / "crss"
    crss.write_text(f"""#!/bin/sh
case "$1" in
  ls) echo '[]';;
  wait) echo 'operator: stop' > {r}/live/sc1.cancel
        i=0; while [ ! -e {reaped} ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
        [ -e {reaped} ] && exit 3; exit 1;;
  reap) : > {reaped};;
esac
""")
    crss.chmod(0o755); monkeypatch.setattr(run, "CRSS", str(crss))
    seen = []; monkeypatch.setattr(run._execute, "save_wip", lambda *a, **k: seen.append(a))
    real = run.worktree
    def dirty(task):
        cwd, tree = real(task)
        (pathlib.Path(tree[1]) / "wip.txt").write_text("half done\n")
        return cwd, tree
    monkeypatch.setattr(run, "worktree", dirty)
    monkeypatch.setattr(run._worktree, "worktree", dirty)
    f = r / "taken" / "sc1.md"; f.write_text(f"cwd: {repo}\nlane: free\nsession: owner-sc1\nDo the thing.\n")
    task = {"id": "sc1", "cwd": str(repo), "brief": "Do the thing.\n", "file": f, "opts": {"session": "owner-sc1"}}
    state, _got, _log = run._observe("free", task)
    assert state == "cancelled", state
    assert reaped.exists(), "the session keeps working after a cancel"
    assert not seen, "a cancelled job must not be continued"


def _worker_setup(r, task):
    run.running.append(task["key"])
    jobs = [task]
    run.take = lambda *a, **k: jobs.pop() if jobs else None
    run.claim.take = lambda *a, **k: jobs.pop() if jobs else None
    run.host_slot = lambda *a, **k: True
    run._offload.host_slot = lambda *a, **k: True
    run.host_hold = lambda *a, **k: False
    run._offload.host_hold = lambda *a, **k: False
    run.host_full = lambda: False
    run._offload.host_full = lambda: False
    run.write_settings = lambda *a, **k: None
    run._worker.write_settings = lambda *a, **k: None
    run.SPACING = 0
    run.R["limits"] = {"job_mem_max": "1G"}
    run.pools.cap["free"], run.pools.active["free"], run.stepped["free"] = 1, 0, time.time()
    real_run = run.run

    def job_run(lane, current):
        try:
            return real_run(lane, current)
        finally:
            (r / "STOP").touch()
    import swarm.core.worker as _w
    _w.run = job_run
    return real_run


def test_host_job_cancel(monkeypatch):
    from swarm.core import worker
    monkeypatch.setattr(worker, "has_scopes", lambda: True)   # the scope is a fake: the test runs the same without systemd
    r = new_root(); repo = r / "repo"; repo.mkdir(); set_root(r)
    state = r / "state"; state.mkdir(); _states.append(state)
    fake = fake_systemd(r / "bin")
    (r / "bin" / "opencode").write_text("#!/usr/bin/env python3\nimport time\nwhile True: time.sleep(1)\n")
    (r / "bin" / "opencode").chmod(0o755)
    old = os.environ["PATH"]; os.environ["PATH"] = str(fake) + ":" + old; os.environ["FAKE_STATE"] = str(state)
    sw = load_swarm(r)
    task = {"id": "host1", "cwd": str(repo), "key": "host1", "brief": "run a fake long job", "file": r / "taken" / "host1.md", "opts": {}}
    task["file"].write_text(f"cwd: {repo}\nlane: free\nRun a fake long job.\n")
    _worker_setup(r, task)
    errors = []

    def target():
        try:
            run.worker("free")
        except BaseException as e:   # noqa: BLE001
            errors.append(e); (r / "STOP").touch()
    th = threading.Thread(target=target); th.start(); _threads.append(th)
    pidfile = state / "swarmjob-host1.pid"
    try:
        deadline = time.time() + 10
        while not pidfile.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert pidfile.exists(), errors
        sw.cmd_cancel(argparse.Namespace(id="host1", why="operator test"))
        th.join(10)
        assert not th.is_alive() and not errors, errors
        try:
            os.kill(int(pidfile.read_text()), 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError("the host job is still alive")
        assert (r / "done" / "host1.md").exists()
        stopped = [x for x in rows(r) if len(x) > 4 and x[2] == "host1" and x[3] == "stopped"]
        assert len(stopped) == 1 and stopped[0][4] == "cancelled: operator test", rows(r)
        calls = [__import__("json").loads(l) for l in (state / "systemctl.log").read_text().splitlines()]
        assert ["--user", "kill", "--signal=SIGTERM", "swarmjob-host1.scope"] in calls, calls
    finally:
        (r / "STOP").touch()
        (r / "live" / "host1.cancel").write_text("test cleanup\n")
        _kill_recorded(state)
        th.join(15)
        os.environ["PATH"] = old; os.environ.pop("FAKE_STATE", None)


def test_box_job_cancel():
    r = new_root(); repo = git_repo(r); set_root(r)
    task = {"id": "box1job", "cwd": str(repo), "key": "box1job", "brief": "do the thing\n", "file": r / "taken" / "box1job.md", "opts": {}}
    task["file"].write_text(f"cwd: {repo}\nlane: bx\ndo the thing and report it.\n")
    _worker_setup(r, task)
    entered, deleted = threading.Event(), []
    entered_delete = threading.Event()
    keep = (sandbox_a37.available, sandbox_a37.opencode_cmd, sandbox_a37.delete, run.sandbox_once, run.offload_why, run.A37_SLOTS.free, run.api_key)
    try:
        sandbox_a37.available = lambda: True
        sandbox_a37.opencode_cmd = lambda *a, **k: "true"

        def fake_delete(did):
            deleted.append(did); entered_delete.set(); return True
        sandbox_a37.delete = fake_delete
        run.offload_why = lambda *a, **k: "load"
        run._offload.offload_why = lambda *a, **k: "load"
        run.A37_SLOTS.free = lambda: True
        run.api_key = lambda *a, **k: "testkey"
        run.pools.api_key = lambda *a, **k: "testkey"

        def fake_once(lane, t2, tree, log, fresh, timeout=None, only=None, branches=()):
            run.BOXED[t2["id"]] = t2["box_id"] = "box1"
            entered.set()
            assert entered_delete.wait(15), "the watcher must stop the box"
            raise RuntimeError("box stopped under cancel")
        run.sandbox_once = fake_once
        run._offload.sandbox_once = fake_once
        run.BOX_FAILS.clear()
        sw = load_swarm(r)
        errors = []

        def target():
            try:
                run.worker("bx")
            except BaseException as e:   # noqa: BLE001
                errors.append(e); (r / "STOP").touch()
        th = threading.Thread(target=target); th.start(); _threads.append(th)
        try:
            assert entered.wait(10), errors
            sw.cmd_cancel(argparse.Namespace(id="box1job", why="wrong brief"))
            th.join(20)
            assert not th.is_alive() and not errors, errors
            assert deleted == ["box1"], deleted
            assert (r / "done" / "box1job.md").exists()
            stopped = [x for x in rows(r) if len(x) > 4 and x[2] == "box1job" and x[3] == "stopped"]
            assert len(stopped) == 1 and stopped[0][4] == "cancelled: wrong brief", rows(r)
            assert not [x for x in rows(r) if len(x) > 4 and x[3] == "offload failed, needs host"], "no host fallback after a cancelled box"
        finally:
            (r / "STOP").touch(); entered_delete.set(); th.join(20)
    finally:
        sandbox_a37.available, sandbox_a37.opencode_cmd, sandbox_a37.delete, run.sandbox_once, run.offload_why, run.A37_SLOTS.free, run.api_key = keep


def test_stop_box_uses_the_open_providers_delete():
    from swarm.boxes import offload
    called = []
    offload.BOX_DELETE["swarm-cancel-1"] = lambda did: called.append(did) or True
    try:
        assert offload.stop_box("swarm-cancel-1") is True
    finally:
        offload.BOX_DELETE.pop("swarm-cancel-1", None)
    assert called == ["swarm-cancel-1"]


def test_add_never_queues_a_literal_key_and_keeps_a_rejected_brief(capsys, monkeypatch):
    monkeypatch.delenv("TMUX", raising=False)
    r = new_root(); repo = r / "repo"; repo.mkdir(); sw = set_root(r); posts = []
    sw.post_bus = lambda summary, key, **kw: posts.append(key) or True
    key = "sk-live-" + "abcdefgh12345678"

    def add(tid, text):
        f = r / f"{tid}.md"; f.write_text(text)
        with pytest.raises(SystemExit):
            sw.cmd_add(argparse.Namespace(file=str(f), id=tid, repo=None, task=None, lane=None, where=None,
                                          run=None, model=None, by=None, replace=None))

    add("leak", f"cwd: {repo}\nlane: free\nCall the service with {key} and run the test.\n")
    assert not (r / "queue" / "leak.md").exists()
    said = capsys.readouterr()
    assert key not in said.out + said.err
    add("gone", "cwd: /nonexistent-xyz\nlane: free\nDo the thing and run the check.\n")
    assert (r / "queue-rejected" / "gone.md").exists() and posts.count("brief-gone") == 1, posts
    (r / "queue" / "twice.md").write_text(f"cwd: {repo}\nlane: free\nThe first task.\n")
    add("twice", f"cwd: {repo}\nlane: free\nA different task with the same id.\n")
    assert "The first task." in (r / "queue" / "twice.md").read_text(), "a duplicate id never overwrites"


def test_a_brief_queued_by_a_job_carries_no_literal_key():
    r = new_root(); set_root(r)
    key = "sk-live-" + "abcdefgh12345678"
    f = r / "queue" / "child.md"
    run.queue_brief(f, f"cwd: {r}\nlane: any\nread priv_reports/plan.md and go on with {key}\n")
    text = f.read_text()
    assert key not in text and "privacy: private" in text, text


def test_brief_fix_adds_default_deliverable_for_non_review_briefs_only():
    r = new_root(); sw = set_root(r)
    build = f"cwd: {r}\nlane: any\nFix the parser and run the narrow test.\n"
    out, notes = sw.brief_fix(build, "fix-1", root=r, lanes={"any": {}})
    assert out.rstrip().endswith(B.DELIVERABLE_LINE) and out.count("Deliverable:") == 1
    assert any("Deliverable" in n for n in notes), notes
    assert sw.brief_fix(out, "fix-1", root=r, lanes={"any": {}})[0] == out
    named = f"cwd: {r}\nlane: any\nWrite the report to reports/r.md.\n"
    assert sw.brief_fix(named, "fix-2", root=r, lanes={"any": {}})[0] == named
    review = f"cwd: {r}\nlane: any\nAudit the parser for edge cases.\n"
    assert sw.brief_fix(review, "rv-2", root=r, lanes={"any": {}})[0] == review
    bad = f"cwd: {r}/nope\nlane: any\nFix the parser.\n"
    assert sw.brief_fix(bad, "fix-3", root=r, lanes={"any": {}})[0] == bad
    unknown = f"cwd: {r}\nlane: nope\nFix the parser.\n"
    assert sw.brief_fix(unknown, "fix-4", root=r, lanes={"any": {}})[0] == unknown
    atlim = f"cwd: {r}\nlane: lim\nFix the parser now.\n"
    lim = len(atlim.encode())
    out3, notes3 = sw.brief_fix(atlim, "fix-5", root=r, lanes={"lim": {"brief_max": lim, "cap": 1}, "big": {"brief_max": 99999, "cap": 1}})
    assert "oversized" in " ".join(notes3) and "lane: big" in out3 and B.DELIVERABLE_LINE in out3


def test_an_oversized_brief_is_split_without_losing_lines_or_options():
    r = new_root(); sw = set_root(r)
    lines = [f"line {i}: do a small piece of the work" for i in range(100)]
    text = f"cwd: {r}\nlane: small\nrun: make check\n" + "\n".join(lines)
    out, notes = sw.brief_fix(text, "big", root=r, lanes={"small": {"brief_max": 400, "cap": 1}})
    parts = [p.read_text() for p in (r / "queue").glob("big-p*.md")]
    assert out == "" and (r / "queue" / "big-merge.md").exists(), notes
    assert all(len(p.encode()) <= 400 and "run: make check" in p for p in parts)
    assert all(any(line in p for p in parts) for line in lines)


def test_ask_sends_private_prompts_to_private_lanes_only(swarm_stack, capsys, tmp_path, monkeypatch):
    """swarm ask: --public refuses private data, a literal key is refused, and without a free lane the prompt is queued."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    st = swarm_stack({"pub": lane(privacy="public"), "priv": lane()}, kinds={"scan": ["pub", "priv"]})
    sw = load_swarm(st.root)
    sent = []
    sw.ask_lane_free = lambda *a: True
    sw.ask_run_lane = lambda name, *a: sent.append(name) or ("answer", "", 0, "")
    prompt = st.root / "prompt.txt"

    def ask(text, public):
        prompt.write_text(text)
        sw.cmd_ask(argparse.Namespace(prompt_file=str(prompt), lane="scan", max_lines=5, timeout=0, public=public))

    ask("Count to five.\n", False)
    out = capsys.readouterr().out
    assert sent == ["priv"], "a public-only lane needs --public"
    assert "answer" in out and "lane=priv" in out and "tokens=" in out, out
    with pytest.raises(SystemExit):
        ask("mail bob@example.com\n", True)
    with pytest.raises(SystemExit):
        ask("use sk-live-" + "abcdefgh12345678\n", False)
    assert sent == ["priv"]
    sw.ask_lane_free = lambda *a: False
    ask("Count to six.\n", False)
    queued = list((st.root / "queue").glob("*.md"))
    assert sent == ["priv"] and len(queued) == 1 and "lane: any" in queued[0].read_text()


def test_cli_caps_model_and_doctor_use_temp_routing(swarm_stack, capsys, monkeypatch):
    import json, types
    st = swarm_stack(
        {"haiku": lane(tool="claude", model="haiku-old", cap=1,
                       trailer_by_model={"haiku-old": "h1", "haiku-new": "h2"})},
        bounds={"haiku": [1, 3]},
    )
    sw = load_swarm(st.root)
    sw.ROUTING = st.routing

    sw.cmd_caps(argparse.Namespace(pairs=["haiku=5"]))
    assert json.loads(st.routing.read_text())["lanes"]["haiku"]["cap"] == 3
    assert "haiku\t1\t3\tby hand" in (st.root / "POOL_TUNE.tsv").read_text()

    with pytest.raises(SystemExit):
        sw.cmd_model(argparse.Namespace(pair="haiku=bogus"))
    sw.cmd_model(argparse.Namespace(pair="haiku=haiku-new"))
    assert json.loads(st.routing.read_text())["lanes"]["haiku"]["model"] == "haiku-new"

    calls = []
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or types.SimpleNamespace(stdout="OK\n", stderr="", returncode=0))
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    capsys.readouterr()
    sw.cmd_doctor(argparse.Namespace(lanes=["haiku"]))
    assert len(calls) == 1, calls
    assert calls[-1][:4] == ["claude", "-p", "--model", "haiku-new"], calls
    assert "haiku" in capsys.readouterr().out
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: types.SimpleNamespace(stdout="", stderr="provider offline\n", returncode=0))
    with pytest.raises(SystemExit): sw.cmd_doctor(argparse.Namespace(lanes=["haiku"]))
    assert "FAIL" in (out := capsys.readouterr().out) and "provider offline" in out


@pytest.mark.parametrize("work", ["empty", "commit", "dirty"])
def test_cancel_removes_only_empty_worktree(work):
    r = new_root(); repo = git_repo(r); set_root(r)
    f = r / "taken" / "cancel-tree.md"
    f.write_text(f"cwd: {repo}\nlane: free\nDo the thing.\n")
    task = {"id": f.stem, "cwd": str(repo), "file": f, "opts": {}, "brief": "Do the thing."}
    _, task["tree"] = run.worktree(task)
    _, path, branch, base = task["tree"]
    if work == "commit":
        subprocess.run(["git", "-C", path, "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "--allow-empty", "-qm", "progress"], check=True)
    if work == "dirty":
        (path / "draft").write_text("unfinished")
    head = run.git(path, "rev-parse", "HEAD")
    (r / "live" / "cancel-tree.cancel").write_text("stop")
    run.stop_job("free", task, task["tree"])
    assert (r / "done" / f.name).exists()
    assert path.exists() == (work != "empty")
    assert run.git(repo, "rev-parse", "--verify", "refs/heads/" + branch) == (None if work == "empty" else head)
    if work == "dirty":
        assert (path / "draft").read_text() == "unfinished"
