"""Grouped box runs: same-project briefs share one prepared box but finish as independent jobs."""
import base64
import hashlib
import json
import re
import pytest
import os
import pathlib
import subprocess
import time

from conftest import git, lane, mkrepo
from fixtures_retry import put_brief, rows_for


def test_box_test_stack_writes_proof_numstats_in_its_temp_root(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()})
    from swarm.core.landing import proof
    assert proof.ROOT == st.root and proof._stats_file(str(tmp_path / "repo")).is_relative_to(st.root / "numstats")


def test_a_retry_suffixed_brief_joins_the_box_group_and_shares_one_setup(swarm_stack, tmp_path, monkeypatch):
    """Chain-suffixed jobs (-cont/-retry reruns of a failed job) are same-project briefs too: they share the box setup."""
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "rc-one", repo, "Make one.txt RCONE.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "rc-two-cont", repo, "Make two.txt RCTWO.", extra="review: none\n", age=110)

    boots = {"n": 0}
    real_boot = job._boot

    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    def opencode_cmd(model, prompt, **kw):
        if "RCONE" in prompt: return "echo one > one.txt; echo VERDICT: land"
        if "RCTWO" in prompt: return "echo two > two.txt; echo VERDICT: land"
        return "echo unrecognised brief >&2; exit 9"

    monkeypatch.setattr(job, "_boot", counting_boot)
    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)

    state, detail = _drive(st, r, worker, "rc-one")

    assert state == "ok", (state, detail)
    assert boots["n"] == 1, "one box setup served the retry-suffixed member too"
    assert (st.root / "done" / "rc-one.md").exists() and (st.root / "done" / "rc-two-cont.md").exists()
    assert git(repo, "show", "lane/rc-one-swarm:one.txt") == "one\n"
    assert git(repo, "show", "lane/rc-two-cont-swarm:two.txt") == "two\n"


def test_a_retry_member_with_a_prior_failed_branch_patch_applies(swarm_stack, tmp_path, monkeypatch):
    """A -cont member resumes its predecessor's branch: the box resets it to that branch tip, not the group boot head, so its patch applies."""
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job

    repo = mkrepo(tmp_path / "repo")
    (repo / "seed.txt").write_text("a\nb\nc\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "base")
    git(repo, "checkout", "-qb", "lane/rc-two-swarm"); (repo / "seed.txt").write_text("A\nb\nc\n")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "prior failed work"); git(repo, "checkout", "-q", "main")

    put_brief(st.root / "queue", "rc-one", repo, "Make one.txt RCONE.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "rc-two-cont", repo, "Make two.txt RCTWO.", extra="review: none\n", age=110)

    boots = {"n": 0}
    real_boot = job._boot

    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    def opencode_cmd(model, prompt, **kw):
        if "RCONE" in prompt: return "echo one > one.txt; echo VERDICT: land"
        if "RCTWO" in prompt: return "head -n1 seed.txt > two.txt; echo VERDICT: land"
        return "echo unrecognised brief >&2; exit 9"

    monkeypatch.setattr(job, "_boot", counting_boot)
    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)

    state, detail = _drive(st, r, worker, "rc-one")

    assert state == "ok", (state, detail)
    assert boots["n"] == 1, "one box setup served the retry member too"
    assert (st.root / "done" / "rc-one.md").exists() and (st.root / "done" / "rc-two-cont.md").exists()
    assert git(repo, "show", "lane/rc-one-swarm:one.txt") == "one\n"
    assert git(repo, "show", "lane/rc-two-cont-swarm:two.txt") == "A\n"
    assert git(repo, "show", "lane/rc-two-cont-swarm:seed.txt") == "A\nb\nc\n", "the retry resumed its predecessor's branch"
    assert not any("fail box-patch" in c for row in rows_for(r, "rc-two-cont") for c in row), rows_for(r, "rc-two-cont")


def test_two_same_project_review_briefs_share_one_box_setup(swarm_stack, tmp_path, monkeypatch):
    """Read-only rv reviews of one repo share one box setup like builds, each closing its own review."""
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job

    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "--short", "HEAD").strip()
    (repo / "reviewed.txt").write_text("change\n")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "reviewed change")
    tip = git(repo, "rev-parse", "HEAD").strip()
    extra = f"repo: {repo}\ncommit: {tip}\n"
    put_brief(st.root / "queue", "rv-alpha", str(tmp_path / "gone-alpha"), f"Independent review of commits {base}..HEAD in this repo.", extra=extra, age=120)
    put_brief(st.root / "queue", "rv-beta", str(tmp_path / "gone-beta"), f"Independent review of commits {base}..HEAD in this repo.", extra=extra, age=110)

    boots = {"n": 0}
    real_boot = job._boot

    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    def opencode_cmd(model, prompt, **kw):
        return "echo 'VERDICT: land'"

    monkeypatch.setattr(job, "_boot", counting_boot)
    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)

    state, detail = _drive(st, r, worker, "rv-alpha")

    assert state == "ok", (state, detail)
    assert boots["n"] == 1, "one box setup served both review briefs"
    assert (st.root / "done" / "rv-alpha.md").exists() and (st.root / "done" / "rv-beta.md").exists()
    assert (st.root / "out" / "rv-beta.free.log").exists()


def test_two_same_project_resolver_briefs_share_one_box_setup(swarm_stack, tmp_path, monkeypatch):
    """Conflict resolvers (res-/resb-/rb-/rbb- ids) of one repo share one box setup like builds, each closing its own resolve."""
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "res-alpha", repo, "Resolve conflicts MARKALPHA.", extra="review: none\npri: 7\n", age=120)
    put_brief(st.root / "queue", "resb-beta", repo, "Resolve conflicts MARKBETA.", extra="review: none\npri: 7\n", age=110)

    boots = {"n": 0}
    real_boot = job._boot

    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    def opencode_cmd(model, prompt, **kw):
        if "MARKALPHA" in prompt: return "echo alpha > alpha.txt; echo VERDICT: land"
        if "MARKBETA" in prompt: return "echo beta > beta.txt; echo VERDICT: land"
        return "echo unrecognised brief >&2; exit 9"

    monkeypatch.setattr(job, "_boot", counting_boot)
    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)

    state, detail = _drive(st, r, worker, "res-alpha")

    assert state == "ok", (state, detail)
    assert boots["n"] == 1, "one box setup served both resolver briefs"
    assert (st.root / "done" / "res-alpha.md").exists() and (st.root / "done" / "resb-beta.md").exists()
    assert (st.root / "out" / "resb-beta.free.log").exists()
    assert git(repo, "show", "lane/res-alpha-swarm:alpha.txt") == "alpha\n"
    assert git(repo, "show", "lane/resb-beta-swarm:beta.txt") == "beta\n"


def test_two_same_project_briefs_share_one_box_setup_and_both_finish(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 2})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job, offload

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "fx-one", repo, "Make one.txt containing one.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "fx-two", repo, "Make two.txt containing two.", extra="review: none\n", age=110)

    creates, uploads, boots = [], [], {"n": 0}

    def create(*a, **kw):
        creates.append("box")
        return "box-1"

    def put(did, path, data):
        data = data.read_bytes() if isinstance(data, pathlib.Path) else data
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(path).write_bytes(data)
        uploads.append(pathlib.Path(path).name)
        return True

    def drs(did, cmd, timeout=300, env=None, bg=None):
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    def opencode_cmd(model, prompt, **kw):
        if "one.txt" in prompt: return "echo one > one.txt; echo VERDICT: land"
        if "two.txt" in prompt: return "test ! -e one.txt && echo two > two.txt; echo VERDICT: land"
        return "echo unrecognised brief >&2; exit 9"

    real_boot = job._boot
    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", create)
    monkeypatch.setattr(agent37, "put", put)
    monkeypatch.setattr(agent37, "KEY_FILE", str(r.ROOT / "oc-key"))   # the fake box writes on this machine
    monkeypatch.setattr(agent37, "get", lambda did, path: pathlib.Path(path).read_bytes())
    monkeypatch.setattr(agent37, "drs", drs)
    monkeypatch.setattr(agent37, "delete", lambda did: True)
    monkeypatch.setattr(agent37, "release", lambda did: True)
    monkeypatch.setattr(agent37, "opencode_cmd", opencode_cmd)
    monkeypatch.setattr(agent37, "watch", lambda *a, **kw: None)
    monkeypatch.setattr(job, "_boot", counting_boot)
    monkeypatch.setattr(r, "offload_why", lambda *a, **kw: "test")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a, **kw: "test")
    monkeypatch.setattr(r, "api_key", lambda *a, **kw: "testkey")
    monkeypatch.setattr(r.pools, "api_key", lambda *a, **kw: "testkey")
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(worker, "_command", lambda *a, **kw: (None, ("fail host-fallback", "-", "-")))

    task = r.take("free")
    assert task and task["id"] == "fx-one"
    r.pools.active["free"] += 1
    start = worker._launch("free", task)
    state, detail, logname = worker.run("free", task)
    worker._finish("free", task, state, detail, logname, start)

    rows = rows_for(r, "fx-one") + rows_for(r, "fx-two")
    assert state == "ok", (state, detail, rows)
    assert creates == ["box"] and boots["n"] == 1, "one box and one snapshot/setup served both briefs"
    assert (st.root / "done" / "fx-one.md").exists() and (st.root / "done" / "fx-two.md").exists()
    assert git(repo, "show", "lane/fx-one-swarm:one.txt") == "one\n"
    assert git(repo, "show", "lane/fx-two-swarm:two.txt") == "two\n"
    missing = subprocess.run(["git", "-C", str(repo), "show", "lane/fx-two-swarm:one.txt"], capture_output=True)
    assert missing.returncode != 0, "the second brief's branch does not contain the first brief's work"
    states = {c[2]: c[3] for c in rows if len(c) > 3 and c[2] in ("fx-one", "fx-two") and c[3] not in ("start", "box group")}
    assert states.get("fx-one") == "ok" and states.get("fx-two") in ("ok", "reviewed"), rows
    assert (st.root / "out" / "fx-two.free.log").exists()


def _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd, drs=None, spy=None):
    """The shared agent37 fakes for one grouped box run; spy sees every group_finish close list."""
    def create(*a, **kw):
        return "box-1"

    def put(did, path, data):
        data = data.read_bytes() if isinstance(data, pathlib.Path) else data
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(path).write_bytes(data)
        return True

    def plain(did, cmd, timeout=300, env=None, bg=None):
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    real = r.group_finish

    def wrapped(*a, **k):
        closed = real(*a, **k)
        if spy: spy(closed or ())
        return closed

    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", create)
    monkeypatch.setattr(agent37, "put", put)
    monkeypatch.setattr(agent37, "KEY_FILE", str(r.ROOT / "oc-key"))   # the fake box writes on this machine
    monkeypatch.setattr(agent37, "get", lambda did, path: pathlib.Path(path).read_bytes())
    monkeypatch.setattr(agent37, "drs", drs or plain)
    monkeypatch.setattr(agent37, "delete", lambda did: True)
    monkeypatch.setattr(agent37, "release", lambda did: True)
    monkeypatch.setattr(agent37, "opencode_cmd", opencode_cmd)
    monkeypatch.setattr(agent37, "watch", lambda *a, **kw: None)
    monkeypatch.setattr(r, "group_finish", wrapped)
    monkeypatch.setattr(r._box_group, "group_finish", wrapped)
    monkeypatch.setattr(r, "offload_why", lambda *a, **kw: "test")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a, **kw: "test")
    monkeypatch.setattr(r, "api_key", lambda *a, **kw: "testkey")
    monkeypatch.setattr(r.pools, "api_key", lambda *a, **kw: "testkey")
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(worker, "_command", lambda *a, **kw: (None, ("fail host-fallback", "-", "-")))


def _drive(st, r, worker, first_id):
    task = r.take("free")
    assert task and task["id"] == first_id
    r.pools.active["free"] += 1
    start = worker._launch("free", task)
    state, detail, logname = worker.run("free", task)
    worker._finish("free", task, state, detail, logname, start)
    return state, detail


def test_disjoint_declared_write_paths_share_one_box_setup(swarm_stack, tmp_path, monkeypatch):
    """Supply-style briefs declare disjoint write paths; that write set is overlap input, not a reason to refuse a group."""
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "supply-one", repo, "Make one.txt containing one.", extra="review: none\npaths: one.txt\ntier: 2\npri: 4\n", age=120)
    put_brief(st.root / "queue", "supply-two", repo, "Make two.txt containing two.", extra="review: none\npaths: two.txt\ntier: 2\npri: 4\n", age=110)
    put_brief(st.root / "queue", "supply-overlap", repo, "Change one.txt again.", extra="review: none\npaths: one.txt\ntier: 2\npri: 4\n", age=100)
    boots = {"n": 0}
    real_boot = job._boot

    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)

    def opencode_cmd(model, prompt, **kw):
        if "one.txt" in prompt: return "echo one > one.txt; echo VERDICT: land"
        if "two.txt" in prompt: return "test ! -e one.txt && echo two > two.txt; echo VERDICT: land"
        return "echo unrecognised brief >&2; exit 9"

    monkeypatch.setattr(job, "_boot", counting_boot)
    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)

    state, detail = _drive(st, r, worker, "supply-one")

    assert state == "ok", (state, detail)
    assert boots["n"] == 1, "one box setup served both declared-path briefs"
    assert (st.root / "done" / "supply-one.md").exists() and (st.root / "done" / "supply-two.md").exists()
    assert (st.root / "queue" / "supply-overlap.md").exists(), "a declared write-path overlap still does not join the group"
    assert git(repo, "show", "lane/supply-one-swarm:one.txt") == "one\n"
    assert git(repo, "show", "lane/supply-two-swarm:two.txt") == "two\n"


def test_a_box_gets_only_its_own_lane_of_the_config(swarm_stack, tmp_path, monkeypatch):
    """No command or uploaded file carries a server address, a key path, a repo list or another lane."""
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({"free": lane(), "otherlane": lane(model="secret/othermodel", base_url="http://192.0.2.9:1/v1")}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "ssh": {"host": "u@192.0.2.7", "key": "/srv/u/hostkey", "deny": ["denied-repo"]}},
                     repos={"private": ["/srv/private-repo"]}, site={"box_host": "u@192.0.2.8", "box_key": "/srv/u/boxkey"})
    r = st.load("run"); worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, ssh
    monkeypatch.setattr(ssh, "available", lambda: False)
    put_brief(st.root / "queue", "cf-one", repo, "Make one.txt.", extra="review: none\n", age=120)
    sent, seen = [], []

    def drs(did, cmd, timeout=300, env=None, bg=None):
        sent.append(cmd)
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    _fake_group_box(monkeypatch, r, worker, agent37, lambda *a, **k: "cp $SWARM_ROUTING seen.json; echo VERDICT-one", drs=drs)
    state, detail = _drive(st, r, worker, "cf-one")
    assert state == "ok", (state, detail)
    cfg = None
    for c in sent:
        m = re.search(r"echo ([A-Za-z0-9+/=]{40,}) \| base64 -d > \S*\.routing", c)
        if m: cfg = base64.b64decode(m.group(1))
    assert cfg is not None, "the routing config never reached the run command"
    plain = "\n".join(sent) + cfg.decode() + "".join(base64.b64decode(x).decode(errors="replace") for x in re.findall(r"(?:%s|echo) '?([A-Za-z0-9+/=]{200,})", "\n".join(sent)))
    for private in ("192.0.2.", "hostkey", "boxkey", "denied-repo", "private-repo", "otherlane", "othermodel"): assert private not in plain, private
    (tmp_path / "r.json").write_bytes(cfg)
    assert list(r.routing.load(tmp_path / "r.json", strict=True)["lanes"]) == ["free"], "the file is a valid config"


def test_group_member_result_lands_before_the_next_job_starts(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "gx-one", repo, "Make one.txt MARKONE.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "gx-two", repo, "Make two.txt MARKTWO.", extra="review: none\n", age=110)
    put_brief(st.root / "queue", "gx-three", repo, "Make three.txt MARKTHREE.", extra="review: none\n", age=100)

    events = []

    def drs(did, cmd, timeout=300, env=None, bg=None):
        if "T0=$(date +%s)" in cmd:
            for marker in ("VERDICT-one", "VERDICT-two", "VERDICT-three"):
                if marker in cmd:
                    events.append(("start", marker)); break
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    def opencode_cmd(model, prompt, **kw):
        if "MARKONE" in prompt: return "echo one > one.txt; echo VERDICT-one"
        if "MARKTWO" in prompt: return "echo two > two.txt; echo VERDICT-two"
        if "MARKTHREE" in prompt: return "echo three > three.txt; echo VERDICT-three"
        return "echo unrecognised brief >&2; exit 9"

    def spy(closed):
        for tid in closed: events.append(("finish", tid))

    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd, drs=drs, spy=spy)
    state, detail = _drive(st, r, worker, "gx-one")
    assert state == "ok", (state, detail)
    starts = [m for kind, m in events if kind == "start"]
    finishes = [t for kind, t in events if kind == "finish"]
    assert starts == ["VERDICT-two", "VERDICT-three", "VERDICT-one"], starts
    two_finish = events.index(("finish", "gx-two")); three_start = events.index(("start", "VERDICT-three"))
    assert two_finish < three_start, events
    assert set(finishes) >= {"gx-two", "gx-three"}, finishes
    assert (st.root / "done" / "gx-two.md").exists() and (st.root / "done" / "gx-three.md").exists()
    assert not (st.root / "queue" / "gx-two.md").exists() and not (st.root / "queue" / "gx-three.md").exists()


def test_group_members_record_their_sandbox_provider_and_box(swarm_stack, tmp_path, monkeypatch):
    """Every job in a shared box names its provider and box id in STATUS, so telemetry box_fill can attach them."""
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "sb-one", repo, "Make one.txt.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "sb-two", repo, "Make two.txt.", extra="review: none\n", age=110)
    put_brief(st.root / "queue", "sb-three", repo, "Make three.txt.", extra="review: none\n", age=100)

    def opencode_cmd(model, prompt, **kw):
        if "Make one.txt" in prompt: return "echo one > one.txt; echo VERDICT-one"
        if "Make two.txt" in prompt: return "echo two > two.txt; echo VERDICT-two"
        if "Make three.txt" in prompt: return "echo three > three.txt; echo VERDICT-three"
        return "echo unrecognised brief >&2; exit 9"

    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)
    state, detail = _drive(st, r, worker, "sb-one")
    assert state == "ok", (state, detail)
    for tid in ("sb-one", "sb-two", "sb-three"):
        sandbox = [c for c in rows_for(r, tid) if len(c) > 5 and c[3] == "sandbox"]
        assert sandbox, (tid, rows_for(r, tid))
        assert sandbox[0][4] == "agent37" and sandbox[0][5] == "box-1", (tid, sandbox)
        rec = json.loads((st.root / "out" / f"{tid}.free.json").read_text())
        assert rec["group_id"] == "sb-one" and rec["setup_s"] >= 0, (tid, rec)


def test_group_raise_during_last_job_keeps_delivered_members_finished_and_releases_the_rest(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job, offload

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "rz-one", repo, "Make one.txt.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "rz-two", repo, "Make two.txt.", extra="review: none\n", age=110)
    put_brief(st.root / "queue", "rz-three", repo, "Make three.txt.", extra="review: none\n", age=100)

    finishes = []

    def drs(did, cmd, timeout=300, env=None, bg=None):
        if "T0=$(date +%s)" in cmd and "VERDICT-one" in cmd:
            raise RuntimeError("box blew up on the primary")
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    def opencode_cmd(model, prompt, **kw):
        if "Make one.txt" in prompt: return "echo one > one.txt; echo VERDICT-one"
        if "Make two.txt" in prompt: return "echo two > two.txt; echo VERDICT-two"
        if "Make three.txt" in prompt: return "echo three > three.txt; echo VERDICT-three"
        return "echo unrecognised brief >&2; exit 9"

    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd, drs=drs, spy=lambda c: finishes.extend(c))
    state, detail = _drive(st, r, worker, "rz-one")

    assert state != "ok", state
    assert sorted(finishes) == ["rz-three", "rz-two"], finishes
    assert finishes.count("rz-two") == 1 and finishes.count("rz-three") == 1, "delivered members are finished exactly once"
    assert (st.root / "done" / "rz-two.md").exists() and (st.root / "done" / "rz-three.md").exists()
    assert not (st.root / "queue" / "rz-two.md").exists() and not (st.root / "queue" / "rz-three.md").exists()
    assert (st.root / "queue" / "rz-one.md").exists() or (st.root / "done" / "rz-one.md").exists()


@pytest.mark.parametrize("leak", ["echo longsecretvalue12345 > leak.txt",
                                  "echo fine > leak.txt; git add -A; git -c user.name=t -c user.email=t@t commit -qm longsecretvalue12345",
                                  "printf 'longsecretvalue12345\\0\\1' > leak.bin"], ids=["file", "commit message", "binary file"])
def test_group_member_result_holding_a_key_is_refused_and_not_written(swarm_stack, tmp_path, monkeypatch, leak):
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job, offload

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "rk-one", repo, "Make one.txt.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "rk-leak", repo, "Make leak.txt.", extra="review: none\n", age=110)
    put_brief(st.root / "queue", "rk-clean", repo, "Make clean.txt.", extra="review: none\n", age=100)

    finishes = []

    def drs(did, cmd, timeout=300, env=None, bg=None):
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    def opencode_cmd(model, prompt, **kw):
        if "Make one.txt" in prompt: return "echo one > one.txt; echo VERDICT-one"
        if "Make leak.txt" in prompt: return leak + "; echo VERDICT-leak"
        if "Make clean.txt" in prompt: return "echo clean > clean.txt; echo VERDICT-clean"
        return "echo unrecognised brief >&2; exit 9"

    monkeypatch.setattr(r, "key_forms", lambda *a, **k: ["longsecretvalue12345"])
    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd, drs=drs, spy=lambda c: finishes.extend(c))
    state, detail = _drive(st, r, worker, "rk-one")

    assert state != "ok", state
    assert "rk-leak" not in finishes and finishes.count("rk-clean") == 1, finishes
    assert not (st.root / "out" / "rk-leak.patch").exists(), "the key result was written to out/"
    assert not (st.root / "done" / "rk-leak.md").exists()
    assert (st.root / "queue" / "rk-leak.md").exists(), "the refused member goes back, as before"
    assert (st.root / "done" / "rk-clean.md").exists(), "the jobs after the refused one still ran and landed"


def test_group_primary_still_gets_its_own_log_patch_and_transcript(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 2})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job, offload

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "pt-one", repo, "Make one.txt PTONE.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "pt-two", repo, "Make two.txt PTTWO.", extra="review: none\n", age=110)

    seen = {}
    starts = []

    def drs(did, cmd, timeout=300, env=None, bg=None):
        if "T0=$(date +%s)" in cmd:
            for marker in ("VERDICT-one", "VERDICT-two"):
                if marker in cmd:
                    starts.append(marker); break
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    def opencode_cmd(model, prompt, **kw):
        if "PTONE" in prompt: return "echo one > one.txt; echo VERDICT-one"
        if "PTTWO" in prompt: return "echo two > two.txt; echo VERDICT-two"
        return "echo unrecognised brief >&2; exit 9"

    monkeypatch.setattr(job, "_collect_transcript", lambda b, did, tid, w: (seen.setdefault("tid", tid), b'{"session": true}')[1])
    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd, drs=drs)
    state, detail = _drive(st, r, worker, "pt-one")

    assert state == "ok", (state, detail)
    assert starts == ["VERDICT-two", "VERDICT-one"], starts
    plog = st.root / "out" / "pt-one.free.log"
    assert plog.exists() and "rc=0" in plog.read_text()
    ppatch = st.root / "out" / "pt-one.patch"
    assert ppatch.exists() and b"one.txt" in ppatch.read_bytes()
    tsess = st.root / "out" / "pt-one.free.session.json"
    assert tsess.exists() and "session" in tsess.read_text(), "the primary keeps its transcript even though it ran last"
    assert re.search(r"-1-[0-9a-f]{8}$", seen["tid"]), "the transcript is the primary's (second to run), not the first member's"
    mlog = st.root / "out" / "pt-two.free.log"
    assert mlog.exists() and "VERDICT-two" in mlog.read_text()


def test_group_claim_respects_repo_and_privacy(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, sandbox={"group_max": 4})
    r = st.load("run")
    repo, other = mkrepo(tmp_path / "repo"), mkrepo(tmp_path / "other")
    put_brief(st.root / "queue", "same", repo, "same project")
    put_brief(st.root / "queue", "other", other, "other project")
    put_brief(st.root / "queue", "private", repo, "same project", extra="privacy: private\n")
    put_brief(st.root / "queue", "pinned-model", repo, "same project", extra="model: other/model\n")
    primary = {"id": "lead", "cwd": str(repo), "brief": "lead", "opts": {}}

    got = r.group_claim("free", primary, most=4)

    assert [t["id"] for t in got] == ["same"]
    assert (st.root / "taken" / "same.md").exists()
    assert (st.root / "queue" / "other.md").exists() and (st.root / "queue" / "private.md").exists()
    assert (st.root / "queue" / "pinned-model.md").exists()


def test_group_claim_refuses_a_job_that_reads_a_private_one(swarm_stack, tmp_path):
    """A public-only lane may not take a follow-up of a private job, alone or as a group member."""
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({"free": lane(public_only=True)}, sandbox={"group_max": 4}, repos={"public": [str(repo)]})
    r = st.load("run")
    (st.root / "done").mkdir(exist_ok=True)
    put_brief(st.root / "done", "secretjob", repo, "the source", extra="privacy: private\n")
    put_brief(st.root / "queue", "fx-secretjob", repo, "fix it")
    put_brief(st.root / "queue", "plain", repo, "same project")
    primary = {"id": "lead", "cwd": str(repo), "brief": "lead", "opts": {}}
    assert [t["id"] for t in r.group_claim("free", primary, most=4)] == ["plain"]


@pytest.mark.parametrize("theirs", ["base\nother\n", "base\n"])
def test_group_patch_that_does_not_apply_leaves_no_commit(swarm_stack, tmp_path, theirs):
    """No .rej file and no conflict marker reaches the member's branch; the patch is kept for a retry."""
    st = swarm_stack({"free": lane()})
    r = st.load("run"); st.load("swarm.core.worker")
    repo = mkrepo(tmp_path / "repo")
    (repo / "b.txt").write_text("base\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "b")
    (repo / "b.txt").write_text("base\nboxes\n"); (repo / "new.txt").write_text("new\n"); git(repo, "add", "-A")
    patch = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--binary"], capture_output=True).stdout
    if theirs == "base\n": patch = patch.replace(b" base", b" gone")
    git(repo, "reset", "-q", "--hard")
    (repo / "b.txt").write_text(theirs); (repo / "c.txt").write_text("c\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "moved on")
    put_brief(st.root / "taken", "gq-two", repo, "Do it.")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    task = {"id": "gq-two", "cwd": str(repo), "brief": "Do it.", "opts": {}, "file": st.root / "taken" / "gq-two.md",
            "tree": (str(repo), str(repo), "main", head), "start": head, "t_start": time.time(), "key": str(repo)}
    r.group_finish("free", [{"id": "lead"}, {"id": "gq-two", "task": task}], [{"id": "gq-two", "rc": 0, "log": "done", "patch": patch}], "agent37", "box-1")
    now = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert now == head and (repo / "b.txt").read_text() == theirs
    assert not list(repo.glob("*.rej")) and not (repo / "new.txt").exists()
    assert (st.root / "out" / "gq-two.patch").read_bytes() == patch
    assert any("fail box-patch" in c for c in rows_for(r, "gq-two"))


def test_group_claim_skips_overlapping_write_sets(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()}, sandbox={"group_max": 4})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "overlap", repo, "Edit same.txt with one change.")
    put_brief(st.root / "queue", "separate", repo, "Edit other.txt with one change.")
    primary = {"id": "lead", "cwd": str(repo), "brief": "Edit same.txt in the lead job.", "opts": {}}

    got = r.group_claim("free", primary, most=4)

    assert [t["id"] for t in got] == ["separate"]
    assert (st.root / "queue" / "overlap.md").exists()



def test_shared_inputs_one_upload_and_pristine_between_members(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    top = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "seed.txt").write_text("seed\n")
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 2},
                     repos={"shared_inputs": {top: [str(shared / "seed.txt")]}})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37

    put_brief(st.root / "queue", "si-one", repo, "Read the shared seed.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "si-two", repo, "Rewrite the shared seed.", extra="review: none\n", age=110)

    uploads = []

    def create(*a, **kw):
        return "box-1"

    def put(did, path, data):
        data = data.read_bytes() if isinstance(data, pathlib.Path) else data
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(path).write_bytes(data)
        uploads.append(pathlib.Path(path).name)
        return True

    def drs(did, cmd, timeout=300, env=None, bg=None):
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout

    def opencode_cmd(model, prompt, **kw):
        if "Read the shared seed" in prompt:
            return f"cat $SWARM_SHARED{shared}/seed.txt > read.txt; echo VERDICT: land"
        if "Rewrite the shared seed" in prompt:
            return f"echo rewritten > $SWARM_SHARED{shared}/seed.txt; echo two > two.txt; echo VERDICT: land"
        return "echo unrecognised brief >&2; exit 9"

    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)
    real_put = agent37.put

    def rec_put(did, path, data):
        data = data.read_bytes() if isinstance(data, pathlib.Path) else data
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(path).write_bytes(data)
        uploads.append(pathlib.Path(path).name)
        return True

    monkeypatch.setattr(agent37, "put", rec_put)
    task = r.take("free")
    assert task and task["id"] == "si-one"
    r.pools.active["free"] += 1
    start = worker._launch("free", task)
    state, detail, logname = worker.run("free", task)
    worker._finish("free", task, state, detail, logname, start)

    tgz = [u for u in uploads if u.startswith("shared-")]
    assert tgz and uploads.count(tgz[0]) == 1, uploads
    assert state == "ok", (state, detail)
    assert (shared / "seed.txt").read_text() == "seed\n"
    read = git(repo, "show", "lane/si-one-swarm:read.txt")
    assert read.strip() == "seed", read
    assert git(repo, "show", "lane/si-two-swarm:two.txt") == "two\n"


def _shared_refusal_run(swarm_stack, tmp_path, monkeypatch, make_inputs, lane_cfg=None):
    repo = mkrepo(tmp_path / "repo")
    top = subprocess.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
    inputs = make_inputs(tmp_path)
    extra_repos = {"safe": [str(repo)]} if (lane_cfg or {}).get("privacy") not in (None, "any") else {}
    st = swarm_stack({"free": lane_cfg or lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 2},
                     repos={"shared_inputs": {top: inputs}, **extra_repos})
    r = st.load("run")
    worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37
    put_brief(st.root / "queue", "rf-one", repo, "One.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "rf-two", repo, "Two.", extra="review: none\n", age=110)

    def opencode_cmd(model, prompt, **kw):
        return "echo x > x.txt; echo VERDICT: land"

    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)
    task = r.take("free")
    assert task and task["id"] == "rf-one"
    r.pools.active["free"] += 1
    start = worker._launch("free", task)
    state, detail, logname = worker.run("free", task)
    worker._finish("free", task, state, detail, logname, start)
    rows = rows_for(r, "rf-one")
    return state, "\n".join("\t".join(c for c in row if c) for row in rows)


def test_shared_inputs_nested_private_refused_on_a_public_lane(swarm_stack, tmp_path, monkeypatch):
    def make(tmp):
        d = tmp / "in"; (d / "nested").mkdir(parents=True)
        (d / "nested" / "priv.txt").write_text("write to someone@example.com\n")
        (d / "ok.txt").write_text("fine\n")
        return [str(d)]
    state, log = _shared_refusal_run(swarm_stack, tmp_path, monkeypatch, make, lane_cfg=lane(privacy="safe"))
    assert state != "ok", state
    assert "refused" in log, log[-400:]


def test_shared_inputs_escaping_link_refused(swarm_stack, tmp_path, monkeypatch):
    def make(tmp):
        d = tmp / "in"; d.mkdir()
        (d / "ok.txt").write_text("fine\n")
        outside = tmp / "outside"; outside.mkdir()
        (outside / "secret.txt").write_text("s\n")
        (d / "link").symlink_to(outside)
        return [str(d)]
    state, log = _shared_refusal_run(swarm_stack, tmp_path, monkeypatch, make)
    assert state != "ok", state
    assert "refused" in log, log[-400:]


def test_shared_inputs_secret_refused(swarm_stack, tmp_path, monkeypatch):
    def make(tmp):
        d = tmp / "in"; d.mkdir()
        (d / "key.txt").write_text("api_key = abcdefgh12345678\n")
        return [str(d)]
    state, log = _shared_refusal_run(swarm_stack, tmp_path, monkeypatch, make)
    assert state != "ok", state
    assert "refused" in log, log[-400:]


def test_unknown_lane_is_public_only_in_box_groups():
    from swarm.boxes import offload
    assert offload.group_public_only("no-such-lane") is True


def test_shared_inputs_configured_without_box_upload_refused(tmp_path, monkeypatch):
    from swarm.boxes import shared
    from swarm.core import pools
    f = tmp_path / "seed.txt"; f.write_text("seed\n")
    monkeypatch.setattr(pools, "R", {"repos": {"shared_inputs": {str(tmp_path): [str(f)]}}})
    with pytest.raises(RuntimeError, match="configured"):
        shared.stage_shared_inputs(object(), "did", str(tmp_path))
    monkeypatch.setattr(pools, "R", {"repos": {}})
    assert shared.stage_shared_inputs(object(), "did", str(tmp_path)) is None


def test_member_commit_is_not_taken_as_the_no_change_primarys_own_branch(swarm_stack, tmp_path, monkeypatch):
    """A grouped member's committed branch must never become the primary's patch when the primary changed nothing."""
    st = swarm_stack({"free": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 2})
    r = st.load("run"); worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37

    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "nc-one", repo, "Make one.txt NCONE.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "nc-two", repo, "Make two.txt NCTWO.", extra="review: none\n", age=110)

    def opencode_cmd(model, prompt, **kw):
        if "NCONE" in prompt: return "echo nothing changed; echo VERDICT-one"
        if "NCTWO" in prompt:
            return ("echo two > two.txt; git add -A; GIT_AUTHOR_DATE='@1000000000 +0000' GIT_COMMITTER_DATE='@1000000000 +0000' "
                    "git -c user.name=x -c user.email=x@x commit -qm agentwork; echo VERDICT-two")
        return "echo unrecognised brief >&2; exit 9"

    _fake_group_box(monkeypatch, r, worker, agent37, opencode_cmd)
    state, detail = _drive(st, r, worker, "nc-one")

    assert state == "ok" and detail.endswith("no-change"), (state, detail)
    assert subprocess.run(["git", "-C", str(repo), "show", "lane/nc-one-swarm:two.txt"], capture_output=True).returncode != 0
    assert not (st.root / "out" / "nc-one.patch").exists()
    assert git(repo, "show", "lane/nc-two-swarm:two.txt") == "two\n"


def test_group_release_logs_a_move_failure_and_releases_the_rest(monkeypatch, caplog):
    from swarm.boxes import group

    class File:
        def __init__(self, name): self.name = name
        def exists(self): return True

    moved = []
    class Run:
        QUEUE = "queue"
        def move(self, f, to):
            if f.name == "bad": raise OSError("move failed")
            moved.append((f.name, to))

    monkeypatch.setattr(group, "_run", Run())
    with caplog.at_level("DEBUG", logger="swarm.boxes.group"):
        group.group_release([{"id": "bad", "file": File("bad")}, {"id": "good", "file": File("good")}])
    assert moved == [("good", "queue")]
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "box group release failed id=bad: OSError" in msg


def test_group_finish_logs_a_failed_failure_note_and_returns(monkeypatch, caplog):
    from swarm.boxes import group

    class Run:
        def note(self, *a): raise RuntimeError("note failed")
        def scrub(self, text): raise RuntimeError("scrub failed")

    monkeypatch.setattr(group, "_run", Run())
    with caplog.at_level("DEBUG", logger="swarm.boxes.group"):
        closed = group.group_finish("free", [{"id": "lead"}, {"id": "two", "task": {"id": "two"}}], [{"id": "two"}], "agent37", "box-1")
    assert closed == []
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "box group finish failure note failed id=two: RuntimeError" in msg


def test_group_finish_logs_blocked_memory_and_reset_failures(tmp_path, monkeypatch, caplog):
    from swarm.boxes import group

    class Fails(dict):
        def __setitem__(self, k, v): raise RuntimeError("fails write failed")

    class Run:
        OUT = tmp_path
        BOX_FAILS = Fails()
        def scrub(self, text): return text
        def note(self, *a): pass
        def write_settings(self, *a): pass
        def git(self, *a): return ""
        def reset_tree(self, *a): raise RuntimeError("reset failed")
        def base(self, tid): return tid
        def blocked_report(self, *a, **k): return "all", "blocked reason"
        def _finish(self, *a, **k): pass

    task = {"id": "two", "tree": ("box", tmp_path / "tree"), "start": 1.0}
    monkeypatch.setattr(group, "_run", Run())
    with caplog.at_level("DEBUG", logger="swarm.boxes.group"):
        closed = group.group_finish("free", [{"id": "lead"}, {"id": "two", "task": task}],
                                    [{"id": "two", "rc": 0, "log": "log"}], "agent37", "box-1")
    assert closed == ["two"]
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "box group blocked memory update failed id=two: RuntimeError" in msg
    assert "box group reset_tree failed id=two: RuntimeError" in msg


def test_a_competing_lane_cannot_take_a_same_project_brief_before_the_box_group_claims_it(swarm_stack, tmp_path, monkeypatch):
    """The group is claimed at take time, under the claim lock, so an idle lane cannot take the same-project sibling first."""
    st = swarm_stack({"free": lane(), "other": lane()}, agent37={"pool_max": 1},
                     sandbox={"provider": ["agent37"], "run_timeout_s": 60, "group_max": 3})
    r = st.load("run"); worker = st.load("swarm.core.worker")
    from swarm.boxes import agent37, job
    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "cp-one", repo, "Make one.txt ONE.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "cp-two", repo, "Make two.txt TWO.", extra="review: none\n", age=110)
    boots = {"n": 0}
    real_boot = job._boot
    def counting_boot(*a, **kw):
        boots["n"] += 1
        return real_boot(*a, **kw)
    def create(*a, **kw): return "box-1"
    def put(did, path, data):
        pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(path).write_bytes(data.read_bytes() if hasattr(data, "read_bytes") else data)
        return True
    def drs(did, cmd, timeout=300, env=None, bg=None):
        r0 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r0.returncode, r0.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r0.stdout else r0.stdout
    def opencode_cmd(model, prompt, **kw):
        if "ONE" in prompt: return "echo one > one.txt; echo VERDICT: land"
        if "TWO" in prompt: return "echo two > two.txt; echo VERDICT: land"
        return "echo unrecognised >&2; exit 9"
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", create)
    monkeypatch.setattr(agent37, "put", put)
    monkeypatch.setattr(agent37, "KEY_FILE", str(r.ROOT / "oc-key"))
    monkeypatch.setattr(agent37, "get", lambda did, path: pathlib.Path(path).read_bytes())
    monkeypatch.setattr(agent37, "drs", drs)
    monkeypatch.setattr(agent37, "delete", lambda did: True)
    monkeypatch.setattr(agent37, "release", lambda did: True)
    monkeypatch.setattr(agent37, "opencode_cmd", opencode_cmd)
    monkeypatch.setattr(agent37, "watch", lambda *a, **kw: None)
    monkeypatch.setattr(job, "_boot", counting_boot)
    monkeypatch.setattr(r, "offload_why", lambda *a, **kw: "test")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a, **kw: "test")
    monkeypatch.setattr(r, "api_key", lambda *a, **kw: "testkey")
    monkeypatch.setattr(r.pools, "api_key", lambda *a, **kw: "testkey")
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(worker, "_command", lambda *a, **kw: (None, ("fail host-fallback", "-", "-")))
    task = worker._claim_scan("free", "agent37")
    assert task and task["id"] == "cp-one"
    assert [t["id"] for t in (task.get("pre_group") or [])] == ["cp-two"]
    assert not (st.root / "queue" / "cp-two.md").exists() and (st.root / "taken" / "cp-two.md").exists()
    stolen = r.take("other")
    assert stolen is None or stolen["id"] != "cp-two", "the idle lane must not take the claimed group member"
    r.pools.active["free"] += 1
    start = worker._launch("free", task)
    state, detail, logname = worker.run("free", task)
    worker._finish("free", task, state, detail, logname, start)
    assert state == "ok", (state, detail)
    assert boots["n"] == 1, "one box setup served both briefs"
    assert (st.root / "done" / "cp-one.md").exists() and (st.root / "done" / "cp-two.md").exists()
    assert git(repo, "show", "lane/cp-one-swarm:one.txt") == "one\n"
    assert git(repo, "show", "lane/cp-two-swarm:two.txt") == "two\n"


def test_disk_low_after_claim_puts_preclaimed_group_members_back(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()}, sandbox={"group_max": 3})
    r = st.load("run"); worker = st.load("swarm.core.worker")
    repo = mkrepo(tmp_path / "repo")
    put_brief(st.root / "queue", "dl-one", repo, "Make one.txt ONE.", extra="review: none\n", age=120)
    put_brief(st.root / "queue", "dl-two", repo, "Make two.txt TWO.", extra="review: none\n", age=110)
    monkeypatch.setattr(r, "offload_why", lambda *a, **kw: "test")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a, **kw: "test")
    task = worker._claim_scan("free", "agent37")
    assert task and task["id"] == "dl-one"
    assert [t["id"] for t in (task.get("pre_group") or [])] == ["dl-two"]
    assert (st.root / "taken" / "dl-two.md").exists()
    seen = {"n": 0}
    def claim(lane, provider):
        seen["n"] += 1
        return task if seen["n"] == 1 else None
    def give_back(t, lane, cool=120):
        (st.root / "STOP").write_text("x")
        t["file"].rename(st.root / "queue" / t["file"].name)
    monkeypatch.setattr(worker, "_claim", claim)
    monkeypatch.setattr(worker, "_ready", lambda *a: True)
    monkeypatch.setattr(r, "disk_low", lambda: True)
    monkeypatch.setattr(r._offload, "disk_low", lambda: True)
    monkeypatch.setattr(r, "give_back", give_back)
    worker.worker("free")
    assert (st.root / "queue" / "dl-one.md").exists()
    assert (st.root / "queue" / "dl-two.md").exists() and not (st.root / "taken" / "dl-two.md").exists()
