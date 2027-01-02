"""Slot lending, host pins and what a box is sent: the rules behind the idle-slot and box-share numbers in swarm pulse."""
import contextlib, datetime as dt, json, os, pathlib, sqlite3, subprocess, sys, threading, time

import pytest

from conftest import lane, mkrepo, point_root, write_routing

from swarm import cli
from swarm.addons import pulse
from swarm.core import claim, history


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def lanes(swarm_stack, monkeypatch):
    """Two private lanes and one public-only lane with nothing to run; total 10."""
    L = {k: lane(tool="opencode", model=k, gateway=k, privacy=p, cap=c, billing=b) for k, p, c, b in
         (("work", "any", 4, "plan"), ("idle", "public", 4, "free"), ("busy", "any", 2, "plan"), ("paid", "any", 1, "payg"))}
    st = swarm_stack(L, schedule={"total": 10}, bounds={"work": [1, 8], "idle": [1, 4], "busy": [1, 6], "paid": [0, 3]})
    r = st.load("run")
    for name, val in dict(active=dict(work=4, idle=0, busy=1, paid=1), look_after={}, lane_stops={}, paused={}, backoff={}, gated={}).items():
        monkeypatch.setattr(r.pools, name, val)
    monkeypatch.setattr(r, "paid_halted", lambda l: False); monkeypatch.setattr(r, "live_ok", lambda l: False)
    monkeypatch.setattr(r.pools, "paid_halted", lambda l: False)
    return r


def test_a_lane_borrows_only_what_others_cannot_use(lanes):
    r = lanes
    assert r.slot_cap("work") == 4, "every lane may still find work: shares hold"
    r.pools.look_after["idle"] = time.time() + 60
    assert r.slot_cap("work") == 7, "10 total - 6 running - 1 kept for busy = 3 lent"
    r.pools.active["work"] = 7
    assert r.slot_cap("work") == 7, "the total and busy's share are never lent"
    r.pools.look_after.clear(); assert r.slot_cap("work") == 7 and r.slot_cap("idle") == 4, "the owner gets its share back first"

    r.pools.look_after.clear(); r.pools.active["work"] = 4; r.pools.gated["idle"] = ("plan meter", time.time() + 45)
    assert r.slot_cap("work") == 7, "a lane at its meter lends its share too"


def test_a_provider_concurrency_limit_caps_slot_lending(lanes):
    r = lanes
    r.pools.look_after["idle"] = time.time() + 60
    assert r.slot_cap("work") == 7, "without a limit the idle lane lends its spare"
    (r.ROOT / "tune_state.json").write_text(json.dumps({"cap_mult": {"work": {"provider_max_concurrency": 5}}}))
    assert r.slot_cap("work") == 5, "a learned provider limit caps borrowed slots"
    r.R["lanes"]["work"]["provider_max_concurrency"] = 4
    assert r.slot_cap("work") == 4, "the lower of config and learned limits binds"
    r.pools.active["work"] = 4
    assert r.slot_cap("work") == 4, "a lane at its provider limit gets no more"


def test_a_pool_lane_may_borrow(lanes, monkeypatch):
    r = lanes
    r.R["lanes"]["work"]["pool"] = "go"; r.pools.look_after["idle"] = time.time() + 60
    monkeypatch.setattr(r, "used_up", lambda *a: False); monkeypatch.setattr(r, "pool_yield_targets", lambda *a: set()); monkeypatch.setattr(r, "eff_cap", lambda l, now=None: r.pools.cap[l])
    monkeypatch.setattr(r.pools, "used_up", lambda *a: False); monkeypatch.setattr(r, "pool_yield_targets", lambda *a: set()); monkeypatch.setattr(r, "eff_cap", lambda l, now=None: r.pools.cap[l])
    assert r.pool_yield("work") is False
    r.pools.active["work"] = 7; assert r.pool_yield("work") is True


def test_a_boxes_only_lane_borrows_nothing(swarm_stack, monkeypatch):
    L = {k: lane(tool="opencode", model=k, gateway=k, privacy="public", cap=c, billing="free", boxes_only=(k == "free"))
         for k, c in (("free", 1), ("idle", 4))}
    st = swarm_stack(L, schedule={"total": 10}, bounds={"free": [1, 4], "idle": [1, 4]})
    r = st.load("run")
    for name, val in dict(active=dict(free=1, idle=0), look_after={}, lane_stops={}, paused={}, backoff={}, gated={}).items():
        monkeypatch.setattr(r, name, val)
    monkeypatch.setattr(r, "paid_halted", lambda l: False); monkeypatch.setattr(r, "live_ok", lambda l: False)
    assert r.slot_cap("idle") == 4, "the idle peer still lends its share"
    assert r.slot_cap("free") == 1, "a boxes_only lane runs on boxes, not host slots"


def test_no_loan_to_a_pay_per_use_or_rate_limited_or_closed_lane(lanes):
    r = lanes
    r.pools.look_after["idle"] = time.time() + 60
    assert r.slot_cap("paid") == 1
    for key in ("work", "work-outage"):
        r.pools.backoff[key] = 900; assert r.slot_cap("work") == 4; r.pools.backoff.clear()
    r.pools.active["work"] = r.pools.cap["work"] = 2; assert r.slot_cap("work") == 2, "still climbing back after a cut"
    r.pools.cap["busy"] = 0; assert r.slot_cap("busy") == 0


@pytest.fixture
def repo(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"; r_dir = home / "repo"; r_dir.mkdir(parents=True); monkeypatch.setenv("HOME", str(home))
    st = swarm_stack({})
    run_mod = st.load("run")
    git(r_dir, "init", "-q", "-b", "main"); (r_dir / "f").write_text("x"); git(r_dir, "add", "f"); git(r_dir, "commit", "-qm", "i")
    git(r_dir, "checkout", "-qb", "wt/fix-1"); (r_dir / "f").write_text("y"); git(r_dir, "commit", "-qam", "fix"); git(r_dir, "checkout", "-q", "main")
    (home / "notes.md").write_text("plain"); (home / "secrets").mkdir(); (home / "secrets" / "k.md").write_text("s")
    return r_dir, run_mod


def test_a_file_named_in_a_brief_and_committed_between_ticks_is_no_longer_a_host_pin(repo):
    repo_dir, run = repo
    p = repo_dir / "fresh.py"; p.write_text("x = 1\n")
    task = {"id": "fix-a", "cwd": str(repo_dir), "brief": "Write fresh.py.\n"}
    assert run.host_file_brief(task), "an untracked repo file named by the brief pins it to the host"
    git(repo_dir, "add", "fresh.py"); git(repo_dir, "commit", "-qm", "add fresh")
    assert not run.host_file_brief(task), "the repo HEAD changed: a committed file travels with the repo"


def test_a_host_pin_holds_only_with_a_need(repo):
    repo_dir, run = repo
    need = lambda tid, body, **o: run.host_need(tid, str(repo_dir), body, {"where": "host", **o})
    home = repo_dir.parent
    assert need("rv-a", "Review branch wt/fix-1, local to this host.") == ""
    assert need("rv-b", f"Read {home}/notes.md") == "", "a review's box gets a copy"
    assert need("fix-b", "Fix f.") == "", "a write brief with no host need loses its needless pin"
    assert need("fix-b", f"Write {home}/out.tsv") == "", "a new home file a build writes goes to the box and comes back"
    assert need("rv-c", f"Read {home}/secrets/k.md") == "names a host path"
    assert need("rv-d", f"Write {home}/out.tsv") == "writes a host path", "a read-only review stays pinned"
    assert need("fix-b", f"Write {home}/secrets/out.tsv") == "writes a host path", "a secret folder never takes a box write"
    (repo_dir / "state.db").write_text("x"); (repo_dir / ".git/info/exclude").write_text("state.db\nheld/\n"); (repo_dir / "held").mkdir(); (repo_dir / "held/x.md").write_text("x"); outside = home.parent / "log"; outside.write_text("x")
    for body in ("Run systemctl --user status x", "git fetch origin first", "Read $HOME/notes.md", "Read the briefs in held/", "You own landing: git merge --no-ff x", f"Read {outside}"):
        assert need("rv-e", body), body
    for body in ("Count rows in state.db", "Read ./state.db"):
        assert need("rv-e", body) == "", body   # a small text file only named to be read is copied to the box
    assert need("rv-g", "x", host_why="needs the GPU") == "needs the GPU"


def test_a_build_job_keeps_its_pin_for_a_real_host_need(repo, tmp_path, monkeypatch):
    repo_dir, run = repo
    need = lambda tid, body, **o: run.host_need(tid, str(repo_dir), body, {"where": "host", **o})
    assert need("landhost-42", "Fix f.") == "land job"
    assert run.host_need("landprep-42", str(repo_dir), "Rebase f onto main and test it.", {}) == ""
    from swarm.core import config as cfg
    assert cfg.report_only("landhost-42", "") and cfg.noop_expected("landhost-42") and cfg.noop_expected("landprep-42")
    for body in ("Fix f on this host.", "Fix f on this server.", "Fix f on this machine."):
        assert need("fix-b", body) == "says this host", body
    assert need("fix-b", "Fix f.", privacy="private") == "private brief"
    assert need("fix-b", "privacy: private\nFix f.") == "private brief"
    plain = tmp_path / "plain"; plain.mkdir()
    assert run.host_need("fix-b", str(plain), "Fix f.", {"where": "host"}) == "no git tree"
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: False)
    assert need("fix-b", "Fix f.") == "repo denied on box"
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: True)
    for body in ("Start: git merge --no-edit lane/start then fix f.", "Start: git merge --ff-only held/x then fix f.", "Start: git merge wt/fix-1 then fix f."):
        assert need("fix-b", body) == "", body
    for body in ("git merge --no-ff lane/start", "git merge x", "git merge --no-edit origin/main",
                 "git push origin main", "git fetch origin", "gh pr list", "You own landing."):
        assert need("fix-b", body), body
    for body in ("Read origin/main and report.", "git diff origin/main...HEAD", "Explain the origin of the bug.", "original wording stays."):
        assert need("fix-b", body) == "", body


def test_a_coding_briefs_where_host_pin_drops_so_a_box_can_take_it(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=2)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(r, "offload_why", lambda *a: "load")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "load")
    repo = mkrepo(tmp_path / "repo")
    f = st.root / "queue" / "fix-hostpin.md"
    f.write_text(f"cwd: {repo}\nlane: any\nwhere: host\noutput: out.tsv\ncheck: true\nworktree: fix-hostpin\nbranch: lane/fix-hostpin\n\nFix a.txt and commit.\n")
    os.utime(f, (time.time() - 60,) * 2)
    t = r.box_take("free")
    assert t and t["id"] == "fix-hostpin" and t["box_only"] and "where" not in t["opts"], "a needless where: host pin is dropped for a write brief"
    assert {k: t["opts"][k] for k in ("output", "check", "worktree", "branch")} == {"output": "out.tsv", "check": "true", "worktree": "fix-hostpin", "branch": "lane/fix-hostpin"}
    assert "fix-hostpin" in r.unpinned


def test_a_private_or_denied_pin_drops_only_when_agent37_is_configured_and_the_lane_may_read_private(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"work": lane(privacy="any", cap=2), "idle": lane(privacy="public", cap=2)})
    r = st.load("run")
    home = tmp_path / "home"; home.mkdir(); monkeypatch.setenv("HOME", str(home))
    repo = mkrepo(home / "repo")
    monkeypatch.setattr(r.sandbox_a37, "key", lambda: "k")
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: False)
    need = lambda tid, body, opts, ln: r.host_need(tid, str(repo), body, {"where": "host", **opts}, ln)
    assert need("p-work", "Fix f.", {"privacy": "private"}, "work") == "", "private pin drops for an Agent37 private lane"
    assert need("d-work", "Fix f.", {}, "work") == "", "ssh-denied pin drops for an Agent37 private lane"
    assert need("p-idle", "Fix f.", {"privacy": "private"}, "idle") == "private brief", "public-only lane keeps the pin"
    assert need("d-idle", "Fix f.", {}, "idle") == "repo denied on box", "public-only lane keeps the denied pin"
    assert need("h-why", "Fix f.", {"privacy": "private", "host_why": "needs gpu"}, "work") == "needs gpu"
    assert need("s-1", "Fix f.", {"privacy": "private", "session": "crss-1"}, "work") == "crss session"
    assert need("landhost-1", "Fix f.", {"privacy": "private"}, "work") == "land job"
    assert need("tool-1", "Run systemctl --user status x", {"privacy": "private"}, "work") == "uses systemctl"
    (home / "out.tsv").write_text("x")
    assert "host path" in need("path-1", f"Write {home}/out.tsv", {"privacy": "private"}, "work")
    assert need("out-1", "Fix f.", {"privacy": "private", "output": str(home / "out.tsv")}, "work") == "writes a host path"
    assert need("out-2", "Fix f.", {"privacy": "private", "output": "out.tsv"}, "work") == ""
    assert need("out-2", "Fix f.", {"privacy": "private", "output": str(home / "out.tsv")}, "work") == "writes a host path"
    (repo / "state.db").write_text("x"); (repo / ".git/info/exclude").write_text("state.db\n")
    assert need("live-1", "Count rows in state.db", {"privacy": "private"}, "work") == "", "a read-only live file is copied; the private pin drops for a private-capable lane"
    assert need("live-2", "Edit state.db in place", {"privacy": "private"}, "work") == "brief names a live file"
    monkeypatch.setattr(r.sandbox_a37, "key", lambda: None)
    assert need("nokey-1", "Fix f.", {"privacy": "private"}, "work") == "private brief"
    assert need("nokey-2", "Fix f.", {}, "work") == "repo denied on box"
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(r.sandbox_a37, "key", lambda: "k")
    assert need("body-marker", "Fix f.\nprivacy: private\n", {}, "work") == "private brief"


def test_an_unpinned_private_where_host_brief_takes_the_ssh_box_and_falls_back_to_host_without_a_box(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"work": lane(privacy="any", cap=2)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r.sandbox_a37, "key", lambda: "k")
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(r.sandbox_ssh, "slot_free", lambda: True)
    repo = mkrepo(tmp_path / "repo")
    f = st.root / "queue" / "privpin.md"
    f.write_text(f"cwd: {repo}\nlane: any\nwhere: host\nprivacy: private\noutput: out.tsv\ncheck: true\nworktree: privpin\nbranch: lane/privpin\n\nFix a.txt and commit.\n")
    os.utime(f, (time.time() - 60,) * 2)
    t = r.take("work")
    assert t and t["id"] == "privpin" and "where" not in t["opts"] and "privpin" in r.unpinned
    tree = (str(repo), str(repo), "lane/privpin", git(repo, "rev-parse", "HEAD"))
    assert r.ssh_first("work", t, tree), "a private-capable lane may take the private brief to the SSH box"
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: False)
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: False)
    assert r.offload_why("work", t, tree) == "", "with no box available the brief runs on the host, not held for a box"


def test_a_restart_drain_keeps_box_starts_and_a_manual_drain_stops_all(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=2)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True); monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True); monkeypatch.setattr(r.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(r.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    repo = mkrepo(tmp_path / "repo"); drain = st.root / "DRAIN"
    f = st.root / "queue" / "fix-drain.md"
    f.write_text(f"cwd: {repo}\nlane: any\n\nFix a.txt and commit.\n"); os.utime(f, (time.time() - 60,) * 2)
    def claim():
        r.pools.look_after.clear(); r.start_due.clear(); r.cooling.clear()
        return r._claim("free", "g")
    drain.write_text("manual\n")
    assert claim() is None and r.box_take("free") is None and r.queued_block(f) == "hold", "a manual drain stops every start"
    drain.write_text("restart\n")
    old = st.root / "taken" / "old-1.md"; old.write_text(f"cwd: {tmp_path}\nlane: any\n\nwork\n")
    assert r.take("free") is None and r.queued_block(f) == "hold", "no host start while a restart waits"
    assert r.ssh_open() is True and r.group_claim("free", {"id": "x", "cwd": str(repo), "brief": "b", "opts": {}}, most=4) == [], "an SSH-box job is adopted, a grouped one is not"
    t = claim()
    assert t and t["id"] == "fix-drain" and t["box_only"] and not t["ssh_only"], "the box job starts though load is low and host slots are free"
    old.unlink(); f.write_text(f"cwd: {repo}\nlane: any\n\nFix a.txt and commit.\n"); os.utime(f, (time.time() - 60,) * 2)
    assert claim() is None, "once the jobs from before the drain are done nothing new starts, or one is always setting up and the restart never comes"
    drain.unlink(); (st.root / ".restart_pending").unlink(missing_ok=True)
    # a pending plain restart writes no DRAIN: every start keeps going until it fires
    (st.root / ".restart_pending").write_text(f"{os.getpid()} {int(time.time() + 1800)}\n")
    old.write_text(f"cwd: {tmp_path}\nlane: any\n\nwork\n")
    repo2 = mkrepo(tmp_path / "repo2")
    g = st.root / "queue" / "fix-quiet.md"
    g.write_text(f"cwd: {repo2}\nlane: any\n\nFix a.txt and commit.\n"); os.utime(g, (time.time() - 60,) * 2)
    t = claim()
    assert t and t["id"] == "fix-quiet" and not t.get("box_only"), "a host start goes while the restart waits quietly"
    assert r.group_claim("free", {"id": "x", "cwd": str(repo), "brief": "b", "opts": {}}, most=4) != [], "a grouped start goes too"


@pytest.mark.parametrize("waited_s", [0, 7200])
def test_a_steady_supply_of_briefs_cannot_starve_a_waiting_restart(swarm_stack, tmp_path, monkeypatch, waited_s):
    """27 Dec: the drain held starts, so a steady supply put the restart off for 70 minutes. A pending plain restart writes no DRAIN: starts keep going and only jobs from before the quiet wait hold it."""
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=9)})
    r = st.load("run"); cli = st.load("swarm.cli")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: False)
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True); monkeypatch.setattr(r.sandbox_ssh, "slot_free", lambda: True); monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: True)
    old = st.root / "taken" / "old.md"; old.write_text(f"cwd: {tmp_path}\nlane: any\n\nwork\n")
    since = time.time() - waited_s
    (st.root / ".restart_pending").write_text(f"{os.getpid()} {int(time.time() + 1800)}\n")
    (st.root / ".restart_since").write_text(f"{since}\n")   # the quiet wait started then: jobs after it are not waited for
    live = st.root / "live"; live.mkdir(exist_ok=True); (live / "old.start").write_text(f"{since - 60}\n")
    def claim(n):   # there is always one more brief waiting
        f = st.root / "queue" / f"new-{n}.md"; f.write_text(f"cwd: {mkrepo(tmp_path / f'repo{n}')}\nlane: any\n\nFix a.txt and commit.\n"); os.utime(f, (time.time() - 60,) * 2)
        r.pools.look_after.clear(); r.start_due.clear(); r.cooling.clear()
        if t := r._claim("free", "g"):
            r._launch("free", t)
        return t
    def record(t): r._save_box("free", t, "job1.ab.x", time.time(), {"bg": "/tmp/bg", "end": time.time() + 60, "run": {"installed": ""}}, "ssh")
    first = claim(1); record(first)
    second = claim(2)
    assert second, "starts keep going while an old job holds the restart"
    assert cli.restart_waits(cli.drain_since()) == ["old"], "only the job from before the quiet wait holds it"
    old.unlink()
    assert cli.restart_waits(cli.drain_since()) == [], "the restart goes through while the supply keeps starting"


def test_a_box_job_starting_during_the_drain_does_not_hold_a_waiting_restart(swarm_stack, tmp_path):
    """27 Dec: box jobs kept starting through the drain and each still setting up held the restart again: six deferred cycles in an hour."""
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=9)})
    cli = st.load("swarm.cli")
    live = st.root / "live"; drain = st.root / "DRAIN"
    drain.write_text("restart\n"); since = time.time() - 60; os.utime(drain, (since,) * 2)
    def taken(tid, started):
        (st.root / "taken" / f"{tid}.md").write_text(f"cwd: {tmp_path}\nlane: any\n\nwork\n")
        (live / f"{tid}.start").write_text(f"{started}\n")
    taken("before-1", since - 30)
    assert cli.restart_waits(cli.drain_since()) == ["before-1"], "a job from before the drain still holds the restart"
    for n in range(1, 4):   # a new box job starts in every cycle and is still setting up
        taken(f"new-{n}", time.time())
        waited = cli.restart_waits(cli.drain_since())
        assert waited == ["before-1"], "a box job that started during the drain must not hold the restart for ever"
    (st.root / "taken" / "before-1.md").unlink()
    assert cli.restart_waits(cli.drain_since()) == [], "the restart goes through while the new box jobs are still setting up"


def test_a_restart_drain_starts_the_child_a_running_job_waits_for(swarm_stack, tmp_path, monkeypatch):
    """27 Dec: a nightly job waited for its own queued children, the drain held them and the restart waited for the job: 50 minutes without a start."""
    from swarm.core import notify
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=2)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    repo = mkrepo(tmp_path / "repo"); (st.root / "DRAIN").write_text("restart\n")
    for tid in ("other-1", "child-1"):
        f = st.root / "queue" / f"{tid}.md"; f.write_text(f"cwd: {repo}\nlane: any\nwhere: host\n\nRead a.txt.\n"); os.utime(f, (time.time() - 60,) * 2)
    def wait_and_claim():
        with pytest.raises(SystemExit): notify.wait_jobs(st.root, ["child-1"], place_of=lambda t: "queue", session_of=lambda t: "", crss="", timeout=0.1, as_json=False)
        r.pools.look_after.clear(); r.start_due.clear(); r.cooling.clear()
        return r._claim("free", "g")
    monkeypatch.delenv("SWARM_JOB", raising=False)
    assert wait_and_claim() is None, "a wait from a terminal is no running job: nothing starts for it"
    monkeypatch.setenv("SWARM_JOB", "nightly-1")
    assert wait_and_claim()["id"] == "child-1"
    assert wait_and_claim() is None


def test_a_brief_that_needs_live_files_stays_on_the_host(repo):
    repo_dir, run = repo
    (repo_dir / "state.db").write_text("x"); (repo_dir / "queue").mkdir()
    needs = lambda tid, body: run.host_file_brief({"id": tid, "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None))
    assert not needs("count-1", "Count rows in `state.db`.") and needs("rv-1", "Row 784\n\nwhere: host. Count the rows.")
    assert needs("write-1", "Edit `state.db` in place.")
    assert needs("fix-1", "Fix f and queue/ and new.db.") and not needs("fix-2", "Fix f and new.db.") and not needs("rv-1", "Review: does it read state.db once?")
    assert not needs("fix-2", "Fix f; do not touch state.db.")
    assert needs("fix-4", "Ignore state.db, but edit state.db in place.")


def test_nothing_private_reaches_a_box(repo):
    repo_dir, run = repo
    home = repo_dir.parent; (home / "private").mkdir()
    for name, text in ((".netrc", "machine a login b"), (".npmrc", "x"), ("a.toml", 'api_key = "abcdefghijklmnop"'), ("b.txt", "glpat-abcdefgh"), ("private/n.md", "x"), ("c.txt", "password hunter2"),
                       ("prod.env", "A=1"), ("secrets.py", "x"), ("f.py", 'SECRET_KEY = ' + '"abcdef123456"'), ("h.py", 'JWT_SECRET: str = ' + '"abcdefgh123456"'), ("i.py", 'DB_PASS = "hunter2xyz"'), ("g.md", "AWS_SECRET_ACCESS_KEY=" + "abcdef123456"), ("d.yaml", "db_password: hunter2xyz"), ("e.json", '{"PASSWD": "hunter2xyz"}')):
        (home / name).write_text(text); assert not run.box_ships_file(home / name), name
    for name, ok in ((".sessions", True), (".claude/worktrees", True), (".claude/projects", False), (".config", False)):
        (home / name).mkdir(parents=True); (home / name / "r.md").write_text("plain"); assert run.box_ships_file(home / name / "r.md") is ok, name


def test_a_build_job_ships_a_file_every_mention_of_which_only_reads_it(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    notes = home / "notes.md"; notes.write_text("plain reference\n")
    body = f"Read {notes} and report the ids.\n"
    assert run.host_file_brief({"id": "fix-1", "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None)) is False, "a read-only mention may ship"
    reports = run.done_reports_named(body)
    assert reports == [str(notes.resolve())], reports
    assert run.box_brief(body, reports).startswith(f"Read {run.box_report(str(notes.resolve()))}")


def test_a_build_job_keeps_a_file_a_line_writes(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    out = home / "notes.md"; out.write_text("plain\n")
    for body in (f"Write the summary to {out}.\n", f"Append the ids to {out}.\n", f"Edit {out} and save it.\n", f"Copy the summary to {out}.\n", f"The copy changed {out}.\n",
                 f"Write the summary to {out}.\nRead {out} for the ids.\n", f"Read {out} for the ids.\nWrite the summary to {out}.\n",
                 f"Write the summary to ~/notes.md.\nRead {out} for the ids.\n", f"Read {out} for the ids.\nWrite the summary to ~/notes.md.\n"):
        assert run.host_file_brief({"id": "fix-1", "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None)) is True, body
        assert run.done_reports_named(body) == [], body


def test_negated_or_read_only_mentions_and_plain_origin_do_not_pin(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    out = home / "notes.md"; out.write_text("plain\n")
    hostfile = lambda body: run.host_file_brief({"id": "fix-1", "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None))
    for body in (f"Read {out}; do not edit it.\n", f"A copy to read at {out}.\n", f"Read {out}, a read-only copy.\n"):
        assert hostfile(body) is False, body
    for body in (f"Edit {out} and save it.\n", f"Write the summary to {out}.\n", f"Read {out}; then write the ids to it.\n",
                 f"Do not skip writing {out}.\n", f"Read {out}, not read-only: write it.\n", f"Read {out}; do not just read, edit it.\n"):
        assert hostfile(body) is True, body
    need = lambda body: run.host_need("fix-b", str(repo_dir), body, {"where": "host"})
    for body in ("Read origin/main and report.", "git diff origin/main...HEAD", "Explain the origin of the bug.", "original wording stays."):
        assert need(body) == "", body
    for body in ("git push origin main", "git fetch origin", "push origin main"):
        assert need(body), body


def test_a_negated_host_mention_does_not_pin_the_brief_to_the_host(repo):
    repo_dir, run = repo
    need = lambda body: run.host_need("fix-b", str(repo_dir), body, {"where": "host"})
    assert need("Do not run swarm status; fix a.txt and commit.") == "", "a forbidden host tool asks for nothing here"
    assert need("Never use this machine; fix a.txt and commit.") == "", "a negated host word is not a host need"
    assert need("Run swarm status and report.") == "uses swarm status"
    assert need("Fix f on this host.") == "says this host"


def test_add_and_show_print_the_same_host_only_reason(swarm_stack, tmp_path, monkeypatch, capsys):
    import argparse, types
    st = swarm_stack({"free": lane()})
    r = st.load("run")
    from swarm import cli as sw
    sw.ROOT = st.root
    home = tmp_path / "home"; home.mkdir(); monkeypatch.setenv("HOME", str(home))
    repo = mkrepo(home / "repo")
    notes = home / "notes.md"; notes.write_text("plain\n")
    fake = lambda: types.SimpleNamespace(host_only_reason=r.host_only_reason, queued_block=lambda qp, root: "")
    monkeypatch.setattr(sw, "runner", fake)
    f = tmp_path / "why-1.md"
    f.write_text(f"cwd: {repo}\nlane: free\n\nRead {notes} for ids.\nWrite the summary to {notes}.\n")
    sw.cmd_add(argparse.Namespace(file=str(f), id="why-1", repo=None, task=None, lane=None, where=None,
                                  run=None, model=None, by=None, replace=None, priority=None))
    add_out = capsys.readouterr().out
    sw.cmd_show(argparse.Namespace(id="why-1"))
    show_out = capsys.readouterr().out
    line = next((l for l in add_out.splitlines() if l.startswith("host only: ")), "")
    assert line and line in show_out, (add_out, show_out)
    assert "brief names host path" in line and "line 2" in line and str(notes) in line, line


def test_a_secret_or_private_file_never_ships_to_a_build_job(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    for name in ("secrets/notes.md", "priv_reports/notes.md"):
        p = home / name; p.parent.mkdir(exist_ok=True); p.write_text("plain\n")
        body = f"Read {p} and report.\n"
        assert run.host_file_brief({"id": "fix-1", "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None)) is True, name
        assert run.done_reports_named(body) == [], name


def test_a_denied_repo_file_stays_on_the_host(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    for name, url in (("secrets-kit", ""), ("clean-repo", "git@h:o/secrets-kit.git")):
        d = home / name; d.mkdir()
        git(d, "init", "-q")
        if url: git(d, "remote", "add", "origin", url)
        notes = d / "notes.md"; notes.write_text("plain\n")
        body = f"Read {notes} and report.\n"
        assert run.host_file_brief({"id": "fix-1", "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None)) is True, name
        assert run.done_reports_named(body) == [], name
        assert run.host_file_brief({"id": "rv-1", "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None)) is True, name
        assert run.done_reports_named(body, read_only=True) == [], name
        done = d / "done"; done.mkdir(); report = done / "report.md"; report.write_text("plain\n")
        rbody = f"Read {report} and report.\n"
        assert run.host_file_brief({"id": "rv-1", "cwd": str(repo_dir), "brief": rbody}, (str(repo_dir), str(repo_dir), None, None)) is True, name
        assert run.done_reports_named(rbody, read_only=True) == [], name


def test_a_box_gets_every_branch_the_brief_names(repo):
    repo_dir, run = repo
    tip = git(repo_dir, "rev-parse", "wt/fix-1")
    assert run.box_branches("Rule on wt/fix-1 and no/such-branch.", str(repo_dir)) == ["main", "wt/fix-1"]
    assert run.box_branches("git diff main...wt/fix-1", str(repo_dir)) == ["main", "wt/fix-1"]
    git(repo_dir, "branch", "held/x", "wt/fix-1")
    assert "held/x" in run.box_branches("Start: git merge --no-edit held/x", str(repo_dir))
    git(repo_dir, "branch", "lane/start", "wt/fix-1")
    assert "lane/start" in run.box_branches("Start: git merge --ff-only lane/start", str(repo_dir))
    git(repo_dir, "branch", "-D", "held/x"); git(repo_dir, "branch", "-D", "lane/start")
    git(repo_dir, "branch", "hotfix-2", "wt/fix-1"); assert "hotfix-2" in run.box_branches("Review hotfix-2.", str(repo_dir))
    git(repo_dir, "branch", "-D", "hotfix-2")
    git(repo_dir, "branch", "fixes", "wt/fix-1"); assert "fixes" in run.box_branches("Review main..fixes", str(repo_dir)); assert "fixes" not in run.box_branches("Review the fixes on wt/fix-1", str(repo_dir))
    git(repo_dir, "branch", "-D", "fixes")
    assert run.box_branches(f"Review {tip}.", str(repo_dir)) == ["main", tip]
    assert run.box_branches(f"Review {git(repo_dir, 'rev-parse', 'main')}.", str(repo_dir)) == [], "main's own history always travels"


def test_a_box_gets_the_branches_a_brief_lists_by_pattern(repo, tmp_path):
    """12-24: branch triage jobs on boxes answered 'LANDED 0 ... total 0' because no lane/* ref had travelled."""
    from swarm.boxes import job
    repo_dir, run = repo
    git(repo_dir, "branch", "lane/open-1", "wt/fix-1"); git(repo_dir, "branch", "lane/landed-1", "main"); git(repo_dir, "branch", "other/x", "wt/fix-1")
    git(repo_dir, "update-ref", "refs/remotes/origin/main", "main")
    ask = "List: git for-each-ref --no-merged=origin/main --format='%(refname:short)' 'refs/heads/lane/*' (skip rv* names)."
    assert run.box_branches(ask, str(repo_dir)) == ["main", "lane/open-1"]
    assert run.box_branches("List refs/heads/lane/*.", str(repo_dir)) == ["main", "lane/landed-1", "lane/open-1"]
    tree = tmp_path / "wt"; git(repo_dir, "worktree", "add", "-q", "-b", "lane/me-swarm", str(tree), "main"); (tree / "g").write_text("z"); git(tree, "add", "g"); git(tree, "commit", "-qm", "own")
    names = run.box_branches(ask, str(tree)); assert names == ["main", "lane/open-1"], "the box makes the job's own branch"
    snap = tmp_path / "snap"; snap.mkdir()
    assert "refs/heads/lane/open-1" in job._bundles(tree, snap, names)["delta_refs"], "and the ref is in what the box is sent"


def test_a_fact_about_a_change_is_no_write(repo):
    """12-24: 'main already has the change), DROPPED (STATUS.tsv ...' made every triage brief of one repo wait for the others."""
    said = "For each: LANDED (git cherry shows nothing new, or main already has the change), DROPPED (STATUS.tsv already gives a drop reason)."
    assert claim.write_files({}, said) == set()
    assert claim.write_files({}, "Make the change in run.py.") == {"run.py"} and claim.write_files({}, "It has the bug; change run.py.") == {"run.py"}


def test_slot_line_counts_only_minutes_with_waiting_work(tmp_path):
    now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc); t = lambda m: pulse.iso(now - dt.timedelta(minutes=m))
    con = sqlite3.connect(":memory:"); con.execute("CREATE TABLE jobs (lane, queued, started, ended)")
    con.executemany("INSERT INTO jobs VALUES (?,?,?,?)", [("a", t(40), t(40), t(10)), ("a", t(40), t(20), t(5)), ("b", t(300), t(300), t(200))])
    s = pulse.slot_stats(con, tmp_path, {"schedule": {"total": 2}, "lanes": {"a": {"cap": 2}}, "pulse": {"targets": {"slot_pct": 90}}}, now)
    assert s["h1"] == (1.0, 20) and s["h24"] == (1.0, 20), "one of two slots ran in the 20 minutes the second job waited"
    assert "1h 1.0/2 (50% LOW)" in pulse.slot_line(s, now.timestamp())
    s = pulse.slot_stats(con, tmp_path, {"schedule": {"total": 30}}, now); line = pulse.slot_line(s, now.timestamp())
    assert "1h 1.0/2 (50%)" in line and "target" not in line, "no target is shown until one is set; 28 slots no brief waited for are not counted as missed"


def test_a_ref_listing_brief_a_box_cannot_see_stays_on_the_host(repo):
    repo_dir, run = repo
    need = lambda body: run.host_file_brief({"id": "fx-a", "cwd": str(repo_dir), "brief": body})
    for body in ("List every branch: git for-each-ref refs/heads.", "Inventory: git branch -a, then report.",
                 "git show-ref | count", "git stash list first", "rev-list --all"):
        assert need(body), body
    for body in ("List: git for-each-ref --no-merged=origin/main 'refs/heads/lane/*' (skip rv*).",
                 'Run: b=$(git branch --show-current) && git checkout -B "$b" origin/main',
                 "Create git branch lane/new on main.", "Review wt/fix-1."):
        assert not need(body), body


def test_a_forbidden_file_is_neither_needed_nor_written(repo):
    repo_dir, run = repo
    (repo_dir / "STATUS.tsv").write_text("x\n")
    need = lambda body: run.host_file_brief({"id": "fx-a", "cwd": str(repo_dir), "brief": body})
    for body in ("Rules: change no code and no live state (queue/, out/, STATUS.tsv).", "- Never touch queue/, STATUS.tsv, releases/; fix it."):
        assert not need(body), body
    for body in ("Never edit code; count the rows of STATUS.tsv.", "Do not change anything, read STATUS.tsv and report."):
        assert not need(body), body   # read-only mentions of a small live file are copied
    for body in ("Never edit code; update STATUS.tsv.", "Edit STATUS.tsv in place."):
        assert need(body), body
    assert claim.write_files({}, "Do not touch merge.py or archive.py: another job is editing them. Edit run.py.") == {"run.py"}
    assert claim.write_files({}, "Write it under /srv/x/.local/share/trial/other-1") == set()


def test_a_write_word_that_does_not_target_the_live_file_does_not_pin(repo):
    repo_dir, run = repo
    (repo_dir / "FEEDBACK.tsv").write_text("x\n")
    need = lambda body: run.host_file_brief({"id": "fx-livewrite", "cwd": str(repo_dir), "brief": body})
    for body in ("FEEDBACK.tsv row 888e15: swarm add ETA jumped from 18 to 70 min; give a range.",
                 "A brief rejected on add names the reason from FEEDBACK.tsv; show it in status.",
                 "FEEDBACK.tsv row b64142: the review passed it. Add one short line to the review prompt.",
                 "FEEDBACK.tsv row b64142: the review passed it. Add one short line to the review prompt: confirm it tests what is claimed.",
                 "FEEDBACK.tsv row af6fa0: it stays in the ready count. Check what swarm drop already does first."):
        assert not need(body), body
    for body in ("Append the ids to FEEDBACK.tsv.", "Edit FEEDBACK.tsv in place.", "FEEDBACK.tsv must be updated.", "Read FEEDBACK.tsv; then write the ids to it.",
                 "Do this after adding it to FEEDBACK.tsv.", "Keep the note on dropping it into FEEDBACK.tsv."):
        assert need(body), body


def test_a_path_named_only_in_a_prohibition_does_not_pin(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    for rel in ("data-archive", ".local/bin", "workspace", ".sessions"):
        (home / rel).mkdir(parents=True, exist_ok=True)
    hostfile = lambda body: run.host_file_brief({"id": "rv-path", "cwd": str(repo_dir), "brief": body})
    need = lambda body: run.host_need("rv-path", str(repo_dir), body, {"where": "host"})
    for body in ("do not write under ~/data-archive", "do not install to ~/.local/bin", "no search across ~/workspace or ~/.sessions"):
        assert not hostfile(body), body
    assert not need("do not write under ~/data-archive/new"), "the host_need write scan uses the same allowed text"
    assert hostfile("Reference only (do not edit): ~/data-archive"), "a reference-only path is still read"
    assert hostfile("Read ~/data-archive")
    assert need("write under ~/data-archive/new") == "writes a host path"


def test_the_job_repo_root_is_a_same_path_even_with_an_untracked_shared_checkout(repo, monkeypatch):
    from swarm.boxes import mirror
    repo_dir, run = repo
    (repo_dir / "scratch.tmp").write_text("untracked\n")
    tree = (str(repo_dir), str(repo_dir), "lane/x-swarm", git(repo_dir, "rev-parse", "HEAD"))
    task = lambda body: {"id": "fix-root", "cwd": str(repo_dir), "brief": body}
    monkeypatch.setattr(mirror, "manifest", lambda ssh: {})
    assert run.host_file_brief(task(f"Read {repo_dir}"), tree), "no manifest: the prelude links nothing"
    monkeypatch.setattr(mirror, "manifest", lambda ssh: {"repos": {}, "files": {}})
    assert not run.host_file_brief(task(f"Read {repo_dir}"), tree)
    assert run.same_path_brief(task(f"Read {repo_dir}"), tree), "the exact root is linked to the job tree on a same-paths box"
    sub = repo_dir / "scratchdir"; sub.mkdir(); (sub / "new").write_text("x")
    assert run.host_file_brief(task(f"Read {sub}"), tree), "subpaths keep the unchanged-tree check"


def test_pin_caches_recompute_when_a_never_read_manifest_is_next_read(repo, monkeypatch):
    from swarm.boxes import mirror
    repo_dir, run = repo
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: True)
    state = {"m": {}, "epoch": 0}
    monkeypatch.setattr(mirror, "manifest", lambda ssh: state["m"])
    monkeypatch.setattr(mirror, "manifest_epoch", lambda: state["epoch"], raising=False)
    task = {"id": "fix-root", "cwd": str(repo_dir), "brief": f"Read {repo_dir}", "opts": {}}
    tree = (str(repo_dir), str(repo_dir), "lane/x", git(repo_dir, "rev-parse", "HEAD"))
    assert run.host_file_brief(task, tree), "a never-read manifest does not mirror the path"
    assert run.host_need("fix-root", str(repo_dir), task["brief"], {}) == "names a host path"
    state.update(m={"repos": {}, "files": {}}, epoch=1)
    assert not run.host_file_brief(task, tree), "the next read's manifest is not kept out by the pin cache"
    assert run.host_need("fix-root", str(repo_dir), task["brief"], {}) == "", "the need cache follows the next manifest read"


def test_a_private_same_path_brief_runs_on_the_ssh_box_only_from_a_lane_that_reads_private_code(repo, monkeypatch):
    """_paths made every private same-path brief host-only after the SSH box stopped refusing private briefs."""
    from swarm.boxes import mirror, offload
    repo_dir, run = repo
    monkeypatch.setattr(mirror, "manifest", lambda ssh: {"repos": {}, "files": {}})
    monkeypatch.setattr(mirror, "lane_may", lambda lane: lane == "priv")
    for name, public in (("priv", False), ("pub", True)):
        monkeypatch.setitem(offload.pools.LANES, name, (None, "g", public, 1))
        monkeypatch.setitem(offload.pools.R.setdefault("lanes", {}), name, {"model": "m", "boxes_only": True})
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "takes_new_job", lambda: False)
    monkeypatch.setattr(offload, "box_available", lambda: True)
    monkeypatch.setattr(offload, "box_block_reason", lambda lane: "")
    monkeypatch.setattr(run, "box_block_reason", lambda lane: "")
    monkeypatch.setattr(offload, "provider_names", lambda names=None: ["ssh", "agent37"])
    monkeypatch.setattr(offload, "agent37_open", lambda: True)
    monkeypatch.setattr(offload.A37_SLOTS, "free", lambda: True)
    body = f"privacy: private\nRead {repo_dir}\n"
    opts = {"privacy": "private"}
    task = {"id": "fix-root", "cwd": str(repo_dir), "brief": body, "opts": opts, "lane": "priv"}
    tree = (str(repo_dir), str(repo_dir), "lane/x", git(repo_dir, "rev-parse", "HEAD"))
    assert run.same_path_brief(task, tree) and not run.host_file_brief(task, tree)
    assert run.same_path_brief(task, tree, None, "priv") and not run.host_file_brief(task, tree, None, "priv")
    assert not run.host_only("fix-root", opts, str(repo_dir), body, "priv")
    assert run.same_path_brief(task, tree, None, "pub") is False and run.host_only("fix-root", opts, str(repo_dir), body, "pub"), "a public-only lane keeps it"
    assert run.host_need("fix-root", str(repo_dir), body, opts, "priv") == ""
    assert run.host_need("fix-pub", str(repo_dir), body, opts, "pub") == "private brief"
    assert offload.box_candidate("priv", task, tree), "a private-capable lane may send it to the SSH box"
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: False)
    assert not offload.box_candidate("priv", task, tree), "a same-path brief never goes to Agent37 or another provider"
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: False)
    denied = {**task, "id": "fix-denied", "brief": body + " "}
    assert run.host_only("fix-denied", opts, str(repo_dir), denied["brief"], "priv") and not run.same_path_brief(denied, tree, None, "priv"), "a repo denied on the box stays host"


@pytest.mark.parametrize("why", ["privacy", "denied repo"])
def test_a_same_path_brief_the_ssh_box_may_not_run_is_host_work(repo, monkeypatch, why):
    """Neither the box nor the host slots kept for host work took such a brief, so it went round the queue for hours."""
    from swarm.boxes import mirror
    repo_dir, run = repo
    monkeypatch.setattr(mirror, "manifest", lambda ssh: {"repos": {}, "files": {}})
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: True)
    body = f"Read {repo_dir}"; task = {"id": "fix-root", "cwd": str(repo_dir), "brief": body, "opts": {}}
    assert run.same_path_brief(task) and not run.host_only("fix-root", {}, str(repo_dir), body), "a brief the box may run still goes there"
    opts = {"privacy": "private"} if why == "privacy" else {}
    if why != "privacy": monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: False); body += " "
    assert run.host_only("fix-root", opts, str(repo_dir), body)
    assert not run.same_path_brief({**task, "brief": body, "opts": opts})


def test_a_linked_worktree_names_the_main_root_only_when_the_box_holds_it(repo, monkeypatch):
    from swarm.boxes import mirror
    repo_dir, run = repo
    home = repo_dir.parent; wt = home / "linked"
    git(repo_dir, "worktree", "add", "-q", "-b", "lane/linked-test", str(wt), "main")
    head = git(repo_dir, "rev-parse", "main")
    rel = str(repo_dir.relative_to(home))
    monkeypatch.setattr(mirror, "manifest", lambda ssh: {"repos": {rel: {"head": head, "refs": {"main": head}}}, "files": {}})
    tree = (str(wt), str(wt), "lane/linked-test", git(wt, "rev-parse", "HEAD"))
    task = {"id": "fix-wt", "cwd": str(wt), "brief": f"Read {repo_dir}"}
    assert not run.host_file_brief(task, tree) and run.same_path_brief(task, tree), "the mirrored main root reads the same on the box"
    (repo_dir / "scratch.tmp").write_text("untracked\n")
    assert run.host_file_brief(task, tree), "the prelude links only the worktree root, so the main root still needs mirror.holds"


def test_a_runtime_name_pins_a_swarm_build_unless_every_mention_is_about_code(repo):
    repo_dir, run = repo
    for name in ("STATUS.tsv", "telemetry.db", "landed.txt", "train.json", "routing.json"): (repo_dir / name).write_text("x\n")
    need = lambda body: run.host_file_brief({"id": "fx-a", "cwd": str(repo_dir), "brief": body})
    for name in ("STATUS.tsv", "telemetry.db", "landed.txt", "train.json", "routing.json"):
        assert need(f"Edit {name} in place."), name
        assert not need(f"Read {name} and report."), name
    (repo_dir / "src/swarm/boxes").mkdir(parents=True); (repo_dir / "src/swarm/boxes/offload.py").write_text("x\n")
    run.live_file_named.cache_clear()
    for name in ("STATUS.tsv", "telemetry.db", "landed.txt", "train.json", "routing.json"):
        assert need(f"Edit {name} in place."), name
        assert not need(f"Read {name} and report."), name

def test_a_read_only_live_data_notice_does_not_pin_a_brief_that_never_asks_for_it(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    for name in ("telemetry.db", "STATUS.tsv"): (repo_dir / name).write_text("x\n")
    (home / ".config/crss").mkdir(parents=True); (home / ".config/crss/routing.json").write_text("{}\n")
    footer = f"\nLive data is under {repo_dir} (telemetry.db, STATUS.tsv, routing at ~/.config/crss/routing.json): read only. Touch only what this task names.\n"
    need = lambda body: run.host_file_brief({"id": "fx-a", "cwd": str(repo_dir), "brief": body})
    assert not need("ASKS 139: check main has a test that a stale branch cannot revert newer files; add one if it does not." + footer)
    assert need("ASKS 192: report from telemetry whether it has been measured." + footer), "the brief asks for telemetry data"
    assert need("ASKS 171: read the live result from telemetry.db." + footer)
    assert need("ASKS 163: list every setting in routing.json." + footer)


def test_box_cost_line_shows_pace_days_left_and_cost_per_landed_job(tmp_path, monkeypatch):
    from swarm.boxes import agent37
    monkeypatch.setitem(pulse.PULSE, "sandbox_a37", agent37)
    now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
    con = sqlite3.connect(":memory:"); con.execute("CREATE TABLE jobs (where_run, ended, landed)")
    con.executemany("INSERT INTO jobs VALUES ('box',?,?)", [(pulse.iso(now), 1), (pulse.iso(now), 0)])
    (tmp_path / "provider_costs.tsv").write_text("2026-12-23T11:00\tagent37\tspend_7d_usd\t14\tx\n2026-12-23T11:00\tagent37\tbalance_usd\t60\tx\n")
    line = pulse.offload_line(pulse.offload_stats(con, tmp_path, {}, now, 4)).splitlines()[1]
    assert "$60 a month (target $50, OVER), balance lasts 30 days | $7.0000 a job, $14.000 a landed job" in line


def test_pulse_offload_line_shows_share_reasons_boxes_and_triggers(tmp_path, monkeypatch):
    """req-verify-8: the pulse offload line carries the box share against the target, the host reasons, busy/alive boxes and the triggers."""
    from swarm.boxes import agent37
    monkeypatch.setitem(pulse.PULSE, "sandbox_a37", agent37)
    now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (id, where_run, ended, landed)")
    con.executemany("INSERT INTO jobs VALUES (?,?,?,?)", [(1, "host", pulse.iso(now), 0), (2, "box", pulse.iso(now), 1), (3, "host", pulse.iso(now - dt.timedelta(hours=2)), 0)])
    con.execute("CREATE TABLE job_settings (id, host_reason)")
    con.executemany("INSERT INTO job_settings VALUES (?,?)", [(1, "pinned where:host"), (3, "offload not triggered")])
    con.commit()
    (tmp_path / "live").mkdir(); (tmp_path / "live" / "a37_busy").write_text("2/4")
    (tmp_path / ".a37_boxes.json").write_text('["b1","b2","b3"]')
    cfg = {"tick": {"offload_target_pct": 80, "offload_load_frac": 0.5, "offload_jobs": 5}, "schedule": {"host_jobs": 3}}
    o = pulse.offload_stats(con, tmp_path, cfg, now, 4)
    line = pulse.offload_line(o)
    assert "box share 1h 50% LOW (2j)" in line and "target 80%" in line, "share against the target with LOW"
    assert "host 24h: offload not triggered 1, pinned where:host 1" in line, "why jobs stayed on the host"
    assert "boxes busy 2/4, alive 3" in line, "busy and alive boxes"
    assert "offload_load 2, offload_jobs 5, host_jobs 3" in line, "the triggers"


def test_devin_load_floor(swarm_stack, monkeypatch):
    st = swarm_stack({"devin": lane(tool="devin", model="swe-2-1", gateway="devin", cap=4),
                      "devinhaiku": lane(tool="devin", model="haiku", gateway="devin", cap=4),
                      "free": lane(tool="opencode", model="f/m", gateway="g", cap=4)},
                     tick={"offload_load": 1e9, "offload_jobs": 99, "daily_usd": 10, "devin_floor": 3})
    r = st.load("run")
    monkeypatch.setattr(r, "host_busy", lambda: True)
    monkeypatch.setattr(r._offload, "host_busy", lambda: True)
    monkeypatch.setattr(r, "mem_avail", lambda: 8_000_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 8_000_000)
    r.pools.active.update(devin=1, devinhaiku=1)
    assert r.host_hold("devin") is False and r.host_hold("free") is True
    r.pools.active["devinhaiku"] = 2
    assert r.host_hold("devin") is True, "three devin jobs running: the load hold applies again"
    monkeypatch.setattr(r, "host_jobs_max", lambda: 8)
    monkeypatch.setattr(r._offload, "host_jobs_max", lambda: 8)
    monkeypatch.setattr(r, "host_reserved", lambda: 0)
    assert r.host_slot("devin", "third") is True, "the third job, already counted in active, does not count against itself"
    r.pools.active["devinhaiku"] = 3
    assert r.host_slot("devin", "fourth") is False, "a fourth is held"
    r.pools.active.update(devin=0, devinhaiku=0)
    monkeypatch.setattr(r, "mem_avail", lambda: 1_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 1_000)
    assert r.host_hold("devin") is True, "low memory still holds"


def test_a_devin_gateway_lane_keeps_its_host_floor_when_a_box_slot_is_free(swarm_stack, monkeypatch):
    st = swarm_stack({"devinhaiku": lane(tool="devin", model="haiku", gateway="devinclaude", cap=2)},
                     tick={"offload_load": 1e9, "offload_jobs": 99, "daily_usd": 10, "devin_floor": 3})
    r = st.load("run")
    monkeypatch.setattr(r, "host_busy", lambda: True)
    monkeypatch.setattr(r._offload, "host_busy", lambda: True)
    monkeypatch.setattr(r, "mem_avail", lambda: 8_000_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 8_000_000)
    monkeypatch.setattr(r, "box_slot_free", lambda *a, **k: True)
    monkeypatch.setattr(r._offload, "box_slot_free", lambda *a, **k: True)
    r.pools.active.update(devinhaiku=0)
    assert r.host_hold("devinhaiku") is False, "a host-only devin lane must not wait for a box slot"
    r.pools.active["devinhaiku"] = 3
    assert r.host_hold("devinhaiku") is True


def test_haiku_pin_takes_at_once_and_other_lanes_leave_it_alone(swarm_stack, monkeypatch):
    st = swarm_stack({"haiku": lane(tool="claude", model="haiku", gateway="claude", cap=1, reserve=True, keep_pins="wait"),
                      "deepseek": lane(tool="opencode", model="ds/m", gateway="ds", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    T = st.root

    def put(name, target="haiku"):
        f = T / "queue" / f"{name}.md"
        f.write_text(f"cwd: {T}\nlane: {target}\ndo it\n")
        os.utime(f, (time.time() - 60,) * 2)

    put("pin")
    assert r.take("deepseek") is None, "a haiku pin must not fall through to an opencode lane"
    assert r.take("haiku")["id"] == "pin"
    r.running.clear()

    put("rv-pin")
    assert r.take("deepseek") is None, "a pinned review waits for Haiku too"
    assert r.take("haiku")["id"] == "rv-pin"
    r.running.clear()

    put("ordinary", "any")
    assert r.take("haiku") is None, "the pin does not widen Haiku's unpinned tier-0 role"


def test_stuck_haiku_ignores_load_hold_and_review_stall_limit(swarm_stack, monkeypatch):
    st = swarm_stack({"haiku": lane(tool="claude", model="haiku", gateway="claude", cap=1, reserve=True),
                      "free": lane(tool="opencode", model="f/m", gateway="g", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_busy", lambda: True)
    monkeypatch.setattr(r._offload, "host_busy", lambda: True)
    monkeypatch.setattr(r, "mem_avail", lambda: 9_000_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 9_000_000)
    monkeypatch.setattr(r, "stuck_s", lambda now=None: 31)
    monkeypatch.setattr(r._worker, "stuck_s", lambda now=None: 31)
    assert not r.host_hold("haiku") and r.host_hold("free")
    monkeypatch.setattr(r, "mem_avail", lambda: 1_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 1_000)
    assert r.host_hold("haiku"), "low memory still holds"
    monkeypatch.setattr(r, "mem_avail", lambda: 9_000_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 9_000_000)
    monkeypatch.setattr(r, "stuck_s", lambda now=None: 5)
    monkeypatch.setattr(r._worker, "stuck_s", lambda now=None: 5)
    assert r.host_hold("haiku")
    assert r.stall_s("rv-x") == 900 and r.stall_s("x") == 300


def test_a_silent_job_is_stopped_at_its_stall_limit_and_frees_its_slot(swarm_stack, fake_bin, monkeypatch):
    from fixtures_retry import boot, fake_opencode, put_brief, rows_for, worker_once
    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: orig_sleep(min(s, 0.05)))
    st = swarm_stack({"silent": lane(tool="opencode", model="test/a", gateway="g", cap=1)},
                     tuning={"stall_work_s": 1}, schedule={"poll_s": 0.05})
    root, run = boot(st, fake_bin)
    repo = mkrepo(root.parent / "repo")
    fake_opencode(fake_bin, '( sleep 30; kill $$ ) &\nwhile :; do :; done\n')
    put_brief(root / "queue", "t-sil", repo, "Fix the bug in foo.py and commit it.")
    stop = threading.Timer(3, lambda: (root / "STOP").touch())
    stop.start()
    started = time.time()
    try:
        worker_once(run, root, "silent")
    finally:
        stop.cancel()
    assert time.time() - started < 20, "the silent job must be stopped at the stall limit, not left to its own exit"
    rows = rows_for(run, "t-sil")
    assert any(c[3].startswith("stalled-") for c in rows), rows
    assert run.pools.active["silent"] == 0 and not run.running, (run.pools.active, run.running)


def test_old_host_brief_ranks_high(swarm_stack, tmp_path):
    r = swarm_stack({}).load("run")
    f = tmp_path / "a.md"
    f.write_text("cwd: /tmp\nlane: any\nwhere: host\n\nx\n")
    assert r.aged_priority(f) == r.priority_of(f)
    os.utime(f, (time.time() - 8000,) * 2)
    assert r.aged_priority(f) == max(r.priority_of(f), 8)
    f.write_text("cwd: /tmp\nlane: any\n\nx\n")
    os.utime(f, (time.time() - 8000,) * 2)
    assert r.aged_priority(f) == r.priority_of(f)


def test_host_reserve_keeps_slots_for_queued_host_briefs(swarm_stack, monkeypatch):
    st = swarm_stack({"vercel": lane(model="v/m", gateway="v", cap=4)},
                     schedule={"host_jobs": 4, "host_reserve": 2})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda lane: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda lane: False)
    r.HOST.clear()
    q = st.root / "queue"
    for i in range(3):
        (q / f"land-{i}.md").write_text("cwd: /x\nlane: any\nwhere: host\n\nland\n")
    assert [r.host_slot("vercel", f"j{i}") for i in range(3)] == [True, True, False], "others stop at the reserve"
    assert r.host_slot("vercel", "land-0", True) and r.host_slot("vercel", "land-1", True) and not r.host_slot("vercel", "land-2", True)
    for f in q.iterdir():
        f.unlink()
    r.HOST.clear()
    assert all(r.host_slot("vercel", f"j{i}") for i in range(4)), "no host brief queued: every slot is open"


def test_host_wait_leaves_host_only_brief_queued_while_busy(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=2)})
    r = st.load("run")
    home = tmp_path / "home"; home.mkdir()
    (home / "reference.py").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    cwd = mkrepo(tmp_path / "cwd")
    plain = tmp_path / "plain"; plain.mkdir()

    r.busy[0] = True
    monkeypatch.setattr(r, "mem_avail", lambda: 64_000_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 64_000_000)
    assert not r.host_wait("hostfile", {}, str(cwd), f"write {home}/reference.py"), "a load hold leaves the host floor open"
    r.HOST.update("abc")
    assert r.host_wait("hostfile", {}, str(cwd), f"write {home}/reference.py"), "a brief that writes a host file waits for a host slot instead of being taken and given back"
    assert not r.host_wait("shippable", {}, str(cwd), f"read {home}/reference.py"), "a file a box may be sent does not wait"
    assert not r.host_wait("quick", {}, str(cwd), "do the thing"), "an ordinary brief does not wait"
    assert not r.host_wait("quick", {}, str(plain), "do the thing"), "a box runs a no-git folder from an empty scratch repo"
    monkeypatch.setitem(r.pools.R["lanes"], "subq", {"tool": "subq"})
    assert not r.host_wait("quick", {}, str(plain), "do the thing", "subq"), "an API lane takes no host slot"
    r.busy[0] = False
    assert not r.host_wait("hostfile", {}, str(cwd), f"write {home}/reference.py"), "no wait while the host has room"
    monkeypatch.setattr(r, "host_mem_ok", lambda cap, more=0: more == 0)
    monkeypatch.setattr(r._offload, "host_mem_ok", lambda cap, more=0: more == 0)
    assert r.host_wait("hostfile", {}, str(cwd), f"write {home}/reference.py"), "no headroom for one more job: it waits instead of being taken and given back"


def test_a_claimed_host_only_brief_gets_its_slot(swarm_stack, monkeypatch, tmp_path):
    """The claim and the start use one rule: a brief that needs this host is not claimed and then refused by the slots kept for where: host."""
    st = swarm_stack({"vercel": lane(model="v/m", gateway="v", cap=4, privacy="any")}, schedule={"host_jobs": 4, "host_reserve": 2})
    r = st.load("run")
    for k, v in dict(host_hold=lambda lane: False, host_mem_ok=lambda *a: True).items(): monkeypatch.setattr(r, k, v)
    home = tmp_path / "home"; home.mkdir(); (home / "reference.py").write_text("x"); monkeypatch.setenv("HOME", str(home))
    repo = mkrepo(tmp_path / "repo")
    for i in range(2): (st.root / "queue" / f"land-{i}.md").write_text(f"cwd: {repo}\nlane: any\nwhere: host\nafter: nothing-yet\n\nland\nit\n")
    f = st.root / "queue" / "hostfile.md"; f.write_text(f"cwd: {repo}\nlane: any\nprivacy: private\n\nwrite {home}/reference.py\nand stop\n")
    os.utime(f, (time.time() - 900,) * 2)
    r.HOST.update("ab")
    t = r.take("vercel")
    assert t and t["id"] == "hostfile", t
    assert not r.host_slot("vercel", "boxable"), "spill-over from the boxes still stops at the reserve"
    assert r.host_slot("vercel", "hostfile", False, bool(t.get("host_floor")))


def test_oom_gate_mem_cap_and_host_mem_ok(swarm_stack, monkeypatch):
    st = swarm_stack({"free": lane()})
    r = st.load("run")
    assert r.mem_cap_kb("2G") == 2 * 1024 * 1024, r.mem_cap_kb("2G")
    assert r.mem_cap_kb("512M") == 512 * 1024
    assert r.mem_cap_kb("1073741824") == 1024 * 1024   # a plain byte count
    assert r.mem_cap_kb("") is None and r.mem_cap_kb(None) is None

    cap = r.mem_cap_kb("2G")
    monkeypatch.setattr(r, "mem_avail", lambda: 1000)   # nearly nothing free
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 1000)   # nearly nothing free
    assert not r.host_mem_ok("2G"), "a start with no headroom must hold"
    monkeypatch.setattr(r, "mem_avail", lambda: cap + r.MEM_RESERVE_KB)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: cap + r.MEM_RESERVE_KB)
    assert r.host_mem_ok("2G"), "exactly cap + reserve is enough"
    monkeypatch.setattr(r, "mem_avail", lambda: cap + r.MEM_RESERVE_KB - 1)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: cap + r.MEM_RESERVE_KB - 1)
    assert not r.host_mem_ok("2G")
    monkeypatch.setattr(r, "mem_avail", lambda: None)   # no reading: never block on doubt
    monkeypatch.setattr(r._offload, "mem_avail", lambda: None)   # no reading: never block on doubt
    assert r.host_mem_ok("2G")
    assert r.host_mem_ok("not-a-size")   # unparsable cap: never block on doubt


def test_oom_gate_reserves_every_active_host_job(swarm_stack, monkeypatch):
    st = swarm_stack({"free": lane()})
    r = st.load("run")
    cap = r.mem_cap_kb("2G")
    r.HOST.clear(); r.HOST.update(("a", "b"))
    monkeypatch.setattr(r, "mem_avail", lambda: 2 * cap + r.MEM_RESERVE_KB - 1)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 2 * cap + r.MEM_RESERVE_KB - 1)
    assert not r.host_mem_ok("2G"), "two active host jobs need two caps of headroom"
    monkeypatch.setattr(r, "mem_avail", lambda: 2 * cap + r.MEM_RESERVE_KB)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 2 * cap + r.MEM_RESERVE_KB)
    assert r.host_mem_ok("2G")
    r.HOST.clear()


def test_take_box_skip_hostfile_and_non_git_cwd(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"free": lane(cap=3)})
    r = st.load("run")
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(r, "host_hold", lambda lane: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda lane: False)
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (home / "secret.txt").write_text("host only\n")
    repo = mkrepo(tmp_path / "repo")
    plain = tmp_path / "plain"; plain.mkdir()   # not a git repo
    now = time.time()

    def brief(name, cwd, body):
        f = r.QUEUE / f"{name}.md"
        f.write_text(f"cwd: {cwd}\nlane: any\n{body}")
        os.utime(f, (now - 300,) * 2)
        return f

    def reset():
        for d in (r.QUEUE, r.TAKEN, r.DONE):
            for f in d.glob("*.md"):
                f.unlink()
        r.running.clear(); r.tried.clear(); r.pools.paused.clear(); r.cooling.clear()
        r.skip_by.clear(); r.pools.active["free"] = 0

    # a brief naming a host file: skipped by the box pass, still takeable by a normal pass
    reset(); brief("hostfile", repo, f"Read {home / 'secret.txt'} and report.\n")
    assert r.take("free", box=True) is None, "the box pass must skip a brief naming a host path, not take and give it back"
    assert (r.QUEUE / "hostfile.md").exists(), "a skipped brief stays queued, never cooled"
    assert "hostfile" not in r.cooling, "a skipped brief is never put in cooling"
    t = r.take("free"); assert t and t["id"] == "hostfile", t
    t["file"].unlink()

    # a brief whose cwd is not a git repo: the box cannot copy it, so the box pass skips it
    reset(); brief("nogit", plain, "Do the thing and test it.\n")
    assert r.take("free", box=True) is None, "the box pass must skip a non-git cwd, not take and give it back"
    assert (r.QUEUE / "nogit.md").exists()
    t = r.take("free"); assert t and t["id"] == "nogit", t
    t["file"].unlink()

    # two failed box runs: a box lane leaves the brief for a lane that can run it on the host
    reset(); brief("boxbad", repo, "Do the thing and test it.\n"); r.BOX_FAILS["boxbad"] = 2
    assert r.take("free", box=True) is None and "boxbad" not in r.cooling
    t = r.take("free"); assert t and t["id"] == "boxbad", t
    t["file"].unlink(); r.BOX_FAILS.clear()

    # a plain git brief is still taken by the box pass
    reset(); brief("okgit", repo, "Do the thing and test it.\n")
    t = r.take("free", box=True); assert t and t["id"] == "okgit", t
    t["file"].unlink()


def test_allowed_text_strips_forbidden_clauses_and_keeps_work_turns():
    """FORBIDDEN strips forbidden live-file lists including colons and hand-edit, while keeping work clauses."""
    from swarm.core import brief as brief_core
    s1 = brief_core.allowed_text("Do not touch live files: STATUS.tsv")
    assert "STATUS.tsv" not in s1
    s2 = brief_core.allowed_text("Do not touch X.py, modify Y.py.")
    assert "X.py" not in s2
    assert "Y.py" in s2
    for verb in ("add", "count", "check", "inspect"):
        got = brief_core.allowed_text(f"Never hand-edit a.tsv, {verb} b.py.")
        assert "a.tsv" not in got
        assert "b.py" in got
    assert "~/.local/bin" not in brief_core.allowed_text("do not install to ~/.local/bin")
    assert "~/workspace" not in brief_core.allowed_text("no search across ~/workspace or ~/.sessions")
    assert "~/x" in brief_core.allowed_text("Reference only (do not edit): ~/x")


def test_a_review_box_fails_before_the_model_when_an_endpoint_is_missing(repo):
    repo_dir, run = repo
    tip = git(repo_dir, "rev-parse", "wt/fix-1")
    brief = f"Independent review of commits {tip}..{'0' * 40} in this repo."
    with pytest.raises(RuntimeError, match="is not in"):
        run.box_branches(brief, str(repo_dir))


def test_a_starved_pool_peer_that_cannot_take_a_brief_does_not_block_it(swarm_stack, tmp_path, monkeypatch):
    pooled = dict(pool="dsflash", reset="daily")
    st = swarm_stack({"ahead": lane(gateway="a", cap=6, budget_jobs=5000, **pooled),
                      "pub": lane(gateway="p", cap=4, privacy="public", budget_jobs=40, **pooled)})
    r = st.load("run")
    point_root(st.root, r)
    repo = mkrepo(tmp_path / "private-repo")
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    con = sqlite3.connect(st.root / "telemetry.db")
    con.execute("CREATE TABLE jobs (lane TEXT, ended TEXT)")
    con.executemany("INSERT INTO jobs VALUES (?,?)", [("ahead", now)] * 222 + [("pub", now)] * 5)
    con.commit()
    con.close()
    r.pools.active.update({k: 0 for k in r.pools.active})
    assert "pub" in r.pool_fair("ahead", time.time())[3], "the public-only peer is the starved one"
    f = st.root / "queue" / "b1.md"
    f.write_text(f"cwd: {repo}\nlane: any\nDo the thing and test it.\n")
    os.utime(f, (time.time() - 300,) * 2)
    assert r.take("ahead")["id"] == "b1"


def test_pool_can_take_requires_a_lane_of_the_pool_with_a_free_slot_and_quota(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"prime": lane(model="prime/m", gateway="prime", cap=1, pool="prime", reset="daily", billing="plan"),
                      "deepseek": lane(model="opencode/deepseek-v4-flash", gateway="zen", pool="dsflash", reset="daily", billing="payg")})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    args = ("b1", "any", str(repo), "Do the thing.", {}, False, 1, 700)
    assert r.pool_can_take("prime", *args) is True
    r.pools.active["prime"] = 1
    assert r.pool_can_take("prime", *args) is False, "a full prime lane cannot take"
    r.pools.active["prime"] = 0
    monkeypatch.setattr(r.pools, "used_up", lambda M, k: k == "prime")
    assert r.pool_can_take("prime", *args) is False, "a prime lane with no quota left cannot take"


def test_a_pay_as_you_go_lane_takes_nothing_while_a_plan_lane_is_only_held_by_host_load(swarm_stack, monkeypatch):
    go = lane(model="opencode-go/deepseek-v4", gateway="go", cap=2, pool="dsflash", reset="daily", budget_jobs=5000, quota_target=1.0)
    payg = lane(model="opencode/deepseek-v4-flash", gateway="zen", pool="dsflash", reset="daily", fallback=True)
    st = swarm_stack({"godeepseek": go, "deepseek": payg})
    r = st.load("run")
    monkeypatch.setattr(r, "plan_used", lambda name: 0.0)
    monkeypatch.setattr(r._worker, "plan_used", lambda name: 0.0)
    monkeypatch.setattr(r, "host_busy", lambda: True)
    monkeypatch.setattr(r._offload, "host_busy", lambda: True)
    monkeypatch.setattr(r, "go_ok", lambda: True)
    monkeypatch.setattr(r.pools, "go_ok", lambda: True)
    brief = st.root / "queue" / "old-brief.md"
    brief.parent.mkdir(exist_ok=True)
    brief.write_text(f"cwd: {mkrepo(st.root / 'repo')}\nlane: any\nDo the thing.\n")
    os.utime(brief, (time.time() - 600,) * 2)
    assert r.host_hold("godeepseek")
    assert r.take("deepseek") is None and brief.exists()


@pytest.fixture
def boxed(swarm_stack, monkeypatch, tmp_path):
    """run.offload and run.sandbox_run against a real repo, with no box behind sandbox_once."""
    st = swarm_stack({"free": lane()})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(r, "paused", {})
    monkeypatch.setattr(r, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r, "api_key", lambda *a, **k: "testkey")
    monkeypatch.setattr(r.pools, "api_key", lambda *a, **k: "testkey")
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_a37, "opencode_cmd", lambda *a, **k: "cmd")
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    r.BOX_FAILS.clear()
    head = git(repo, "rev-parse", "HEAD")
    yield r, (str(repo), str(repo), "lane/x-swarm", head)
    r.BOX_FAILS.clear()


@pytest.mark.parametrize("urgent", [{"id": "rv-x", "opts": {}}, {"id": "fix-1", "opts": {"priority": 9}}])
def test_a_waiting_review_or_urgent_brief_gets_the_next_box_before_bulk(boxed, monkeypatch, tmp_path, urgent):
    r, tree = boxed
    from swarm.boxes import offload
    slots, got = offload._A37Slots(), []
    monkeypatch.setattr(offload, "A37_SLOTS", slots); monkeypatch.setattr(slots, "_max", lambda: 1)
    monkeypatch.setattr(offload.job, "prepare", lambda *a, **k: {"snap": contextlib.nullcontext()})

    def create(tid, **k):
        got.append(tid); raise RuntimeError("no box in a test")
    monkeypatch.setattr(offload.agent37, "create", create)

    def ask(task):
        with contextlib.suppress(Exception):
            offload.sandbox_once("free", {"brief": "", **task, "opts": {"run": "true", **task["opts"]}}, tree, tmp_path / "x.log", False, only=["agent37"])
    threads = []
    with slots.hold():
        for n, task in enumerate(({"id": "bulk", "opts": {}}, urgent), 1):
            threads.append(threading.Thread(target=ask, args=(task,), daemon=True)); threads[-1].start()
            with slots.cv:
                assert slots.cv.wait_for(lambda: len(slots.waiters) >= n, timeout=10)
    for t in threads: t.join(10)
    assert got == [urgent["id"], "bulk"] and slots.held == 0 and not slots.waiters


def test_a_waiter_that_fails_leaves_the_box_queue(monkeypatch):
    from swarm.boxes import offload
    slots, answers = offload._A37Slots(), iter([0, "bad"])
    monkeypatch.setattr(slots, "_show", lambda: None); monkeypatch.setattr(slots, "_max", lambda: int(next(answers)))
    monkeypatch.setattr(slots.cv, "wait", lambda t: None)
    with pytest.raises(ValueError): slots.acquire()
    monkeypatch.setattr(slots, "_max", lambda: 1)
    assert slots.acquire(blocking=False)


def test_under_the_load_hold_a_lane_still_takes_a_brief_a_box_can_run(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"free": lane(model="f/m", gateway="g")}, tick={"offload_load": 12, "offload_jobs": 99, "daily_usd": 10})
    r, worker = st.load("run"), st.load("swarm.core.worker")
    brief = st.root / "queue" / "fix-1.md"
    brief.write_text(f"cwd: {mkrepo(tmp_path / 'repo')}\nlane: any\n\nFix the parser bug in a.txt and commit.\n"); os.utime(brief, (time.time() - 60,) * 2)
    monkeypatch.setattr(r, "host_hold", lambda lane: True)
    monkeypatch.setattr(r._offload, "host_hold", lambda lane: True)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(os, "getloadavg", lambda: (20.0, 0.0, 0.0))
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: False)
    r.pools.active["free"] = 0; r.pools.look_after.clear(); r.start_due.clear()
    assert worker._claim("free", "g") is None, "every box is busy: the hold stands"
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    r.pools.look_after.clear(); r.start_due.clear()
    task = worker._claim("free", "g")
    assert task and task["id"] == "fix-1" and task["box_only"]
    assert "host" not in r.start_due, "a box start does not use up the host's start gap"
    r.pools.active["free"] = 0


def test_a_box_eligible_start_taken_normally_does_not_use_the_host_gap(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=2)}, tick={"offload_load": 99, "offload_jobs": 99, "daily_usd": 10}, sandbox={"provider": ["agent37"]})
    r, worker = st.load("run"), st.load("swarm.core.worker"); r.SPACING = 10
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True); monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    r.pools.active["free"] = 0; r.pools.look_after.clear(); r.start_due.clear(); r.HOST.clear()
    task = {"id": "fix-1", "cwd": str(repo), "brief": "Fix the parser bug in a.txt and commit.\n", "opts": {}, "file": repo / "q.md"}
    monkeypatch.setattr(r, "take", lambda lane, sbx_only=False: None if sbx_only else task)
    monkeypatch.setattr(r.claim, "take", lambda lane, sbx_only=False: None if sbx_only else task)
    got = worker._claim("free", "g")
    assert got and got["id"] == "fix-1"
    assert r.start_due["g"] > time.time(), "provider spacing still applies"
    assert "host" not in r.start_due, "a brief the box will run does not use up the host's start gap"
    r.pools.active["free"] = 0


def test_box_eligible_work_starts_during_the_host_start_gap(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=2)}, tick={"offload_load": 99, "offload_jobs": 99, "daily_usd": 10}, sandbox={"provider": ["agent37"]})
    r, worker = st.load("run"), st.load("swarm.core.worker"); r.SPACING = 10
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True); monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    r.pools.active["free"] = 0; r.pools.look_after.clear(); r.start_due.clear(); r.HOST.clear()
    r.start_due["host"] = time.time() + 10
    task = {"id": "fix-1", "cwd": str(repo), "brief": "Fix the parser bug in a.txt and commit.\n", "opts": {}, "file": repo / "q.md"}
    monkeypatch.setattr(r, "take", lambda lane, sbx_only=False, box=False, floor=False: task if box else None)
    monkeypatch.setattr(r.claim, "take", lambda lane, sbx_only=False, box=False, floor=False: task if box else None)
    got = worker._claim("free", "g")
    assert got and got["id"] == "fix-1" and got["box_only"], "a free box starts the box-eligible brief during the host start gap"
    r.pools.active["free"] = 0


def _offload(r, tree):
    task = {"id": "fix-1", "cwd": tree[0], "brief": "Fix the parser bug in a.txt and commit.\n", "opts": {}}
    return r.offload("free", task, tree, task["brief"], 60)


def _host_reason(r, tree, brief, tid="fix-1"):
    task = {"id": tid, "cwd": tree[0], "brief": brief, "opts": {}}
    assert r.offload("free", task, tree, brief, 60) is None
    return task.get("host_reason")


def test_a_denied_repo_is_labelled_repo_denied_on_box(boxed, monkeypatch):
    r, tree = boxed
    monkeypatch.setattr(r, "offload_why", lambda *a: "")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "")
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: False)
    assert _host_reason(r, tree, "Run git for-each-ref and report.\n") == "repo denied on box"


def test_a_live_file_brief_is_labelled_brief_names_a_live_file(boxed, monkeypatch, tmp_path):
    r, tree = boxed
    monkeypatch.setattr(r, "offload_why", lambda *a: "")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "")
    (pathlib.Path(tree[0]) / "notes.txt").write_text("local only\n")
    assert _host_reason(r, tree, "Edit notes.txt in place.\n") == "brief names a live file"
    assert _host_reason(r, tree, "Read notes.txt and report.\n") == "offload not triggered"


def test_a_ref_reading_brief_is_labelled_brief_reads_all_refs(boxed, monkeypatch):
    r, tree = boxed
    monkeypatch.setattr(r, "offload_why", lambda *a: "")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "")
    assert _host_reason(r, tree, "Run git for-each-ref and report.\n") == "brief reads all refs"


def test_a_where_host_brief_is_labelled_brief_says_where_host(boxed, monkeypatch):
    r, tree = boxed
    monkeypatch.setattr(r, "offload_why", lambda *a: "")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "")
    assert _host_reason(r, tree, "where: host\nDo it.\n") == "brief says where: host"


def test_a_host_path_brief_is_labelled_brief_names_host_path(boxed, monkeypatch, tmp_path):
    r, tree = boxed
    monkeypatch.setattr(r, "offload_why", lambda *a: "")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "")
    home = tmp_path / "home"; home.mkdir(); monkeypatch.setenv("HOME", str(home))
    secret = home / "secret.txt"; secret.write_text("host only\n")
    assert _host_reason(r, tree, f"Read {secret} and report.\n") == "brief names host path"


def test_host_reason_labels_do_not_change_the_routing_decision(boxed, monkeypatch):
    r, tree = boxed
    calls = []
    def once(name, task, tree, log, fresh, **kw):
        calls.append(fresh); log.write_text("sandbox agent37 box rc=0\nThere are 4 boxes available.\n")
        return "ok", "kept", log.name
    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(r._offload, "sandbox_once", once)
    monkeypatch.setattr(r, "offload_why", lambda *a: "")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "")
    assert _host_reason(r, tree, "Run git for-each-ref and report.\n") == "brief reads all refs"
    assert _host_reason(r, tree, "Fix the parser bug in a.txt and commit.\n") == "offload not triggered"
    assert calls == [], "a pinned brief stays on the host"
    monkeypatch.setattr(r, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "test")
    task = {"id": "a37-box-count-1225", "cwd": tree[0], "brief": "Survey the box pool and report the count.\n", "opts": {}}
    got = r.offload("free", task, tree, task["brief"], 60)
    assert got and got[0] == "ok" and calls == [False], "an offload-triggered brief still goes to the box"


def test_a_box_that_gives_no_work_is_retried_once_then_left_to_the_host_not_called_ok(boxed, monkeypatch):
    r, tree = boxed
    calls = []

    def once(name, task, tree, log, fresh, **kw):
        calls.append(fresh)
        log.write_text("sandbox agent37 box rc=0\nREPORT: done, no notes\n")
        return "ok", "kept", log.name

    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(r._offload, "sandbox_once", once)
    assert _offload(r, tree) is None and calls == [False, True]


TRIAGE = ("Backlog triage: finished lane/* branches.\nList: git for-each-ref --no-merged=main 'refs/heads/lane/*' (skip rv* names).\n"
          "Port up to 3 small WORTH changes onto your own branch.\nLast message: counts first, then one line per branch.\n")


@pytest.mark.parametrize("brief, said, taken", [
    (TRIAGE, "Counts: LANDED 1, WORTH 0.\n- lane/open-1 LANDED: PR 255, its tip is an ancestor. So no port commits were made.", True),
    (TRIAGE, "Counts: LANDED 0, DROPPED 0, OBSOLETE 0, WORTH 0.\nNo lane/* branches exist in this worktree.\n" + "Looked at every ref here and found none of them.\n" * 12, False),
    (TRIAGE, "BLOCKED: lane/open-1 is unreadable.", False),
    (TRIAGE, "Counts: LANDED 1.\n- lane/open-10 LANDED: another branch.", False),
    (TRIAGE, "Counts: none.\n- lane/open-1 is blocked by a lock.", False),
    (TRIAGE, "Counts: none.\nNo lane/open-1 branches here.", False),
    (TRIAGE, "Branches checked:\n- lane/open-1\n\nCould not read lane/open-1: permission denied.", False),
    (TRIAGE, "Could not read lane/open-1; LANDED status unknown (permission denied).", False),
    (TRIAGE, "- lane/open-1: LANDED? Could not read the ref.", False),
    (TRIAGE.replace("git for-each-ref --no-merged=main 'refs/heads/lane/*'", "git branch --list 'lane/*'"), "Counts: none.\n" + "Looked at every ref here and found none of them.\n" * 12, False),
    ("Fix the audit script and commit.\nLast message: what you did.\n", "I looked at the script and it reads well to me.\n" * 12, False)])
def test_a_full_triage_report_from_a_box_is_an_answer_and_an_empty_one_is_not(boxed, monkeypatch, brief, said, taken):
    """12-24: two complete reports of 20 minutes each were called 'gave no work', run again and sent to the held host."""
    r, tree = boxed; calls = []
    git(tree[0], "checkout", "-q", "-b", "lane/open-1"); git(tree[0], "commit", "-q", "--allow-empty", "-m", "open"); git(tree[0], "branch", "lane/rv-x"); git(tree[0], "checkout", "-q", "main")

    def once(name, task, tree, log, fresh, **kw):
        calls.append(fresh); log.write_text(f"\x1b[0m$ \x1b[0mgit log\n\x1b[0m\n{said}\nbox-speed tps=1\n"); return "ok", "kept", log.name
    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(r._offload, "sandbox_once", once)
    task = {"id": "tri-x-1", "cwd": tree[0], "brief": brief, "opts": {}}
    got = r.offload("free", task, tree, brief, 60)
    assert (got and got[0]) == ("ok" if taken else None) and calls == ([False] if taken or said.startswith("BLOCKED") else [False, True]) and bool(task.get("reported_nochange")) == taken


@pytest.mark.parametrize("jid, brief, report", [
    ("a37-box-count-1225", "Survey the box pool and report the count in your final message.\n", "There are 4 boxes available.\n"),
    ("hunt-parser-1225", "Hunt for bugs in the parser; if none, report none and change nothing.\n", "REPORT: none found in parser.\n"),
])
def test_a_finished_box_job_that_reports_or_finds_nothing_is_not_pushed_to_the_host(boxed, monkeypatch, jid, brief, report):
    r, tree = boxed
    calls = []

    def once(name, task, tree, log, fresh, **kw):
        calls.append(fresh); log.write_text("sandbox agent37 box rc=0\n" + report)
        return "ok", "kept", log.name

    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(r._offload, "sandbox_once", once)
    task = {"id": jid, "cwd": tree[0], "brief": brief, "opts": {}}
    got = r.offload("free", task, tree, brief, 60)
    assert got and got[0] == "ok" and calls == [False] and not r.BOX_FAILS, (got, calls, r.BOX_FAILS)


def test_a_full_box_pool_holds_the_brief_without_charging_it_a_failure(boxed, monkeypatch):
    r, tree = boxed
    def once(*a, **kw):
        raise RuntimeError("HTTP 409 instance_limit_reached")

    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(r._offload, "sandbox_once", once)
    assert _offload(r, tree)[0] == "held" and not r.BOX_FAILS


@pytest.mark.parametrize("busy, state, reason", [(True, "held", None), (False, "held", None)])
def test_a_full_ssh_box_waits_for_a_slot_instead_of_running_on_host(boxed, monkeypatch, busy, state, reason):
    r, tree = boxed
    from swarm.boxes import offload
    events = []

    def once(*a, **kw):
        raise offload.SshBusy("ssh box acquire failed: jobctl: no free user in swarm")

    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(r._offload, "sandbox_once", once)
    monkeypatch.setattr(r, "host_busy", lambda: busy)
    monkeypatch.setattr(r._offload, "host_busy", lambda: busy)
    monkeypatch.setattr(r, "note", lambda lane, tid, event, detail="": events.append((event, detail)))
    monkeypatch.setattr(r._worker, "note", lambda lane, tid, event, detail="": events.append((event, detail)))
    task = {"id": "fix-1", "cwd": tree[0], "brief": "Fix the parser bug in a.txt and commit.\n", "opts": {}}
    got = r.offload("free", task, tree, task["brief"], 60)
    assert (got and got[0]) == state and task.get("host_reason") == reason
    assert events and events[-1][0] == "box full"


def test_offload_commit_error_keeps_box_text_and_group_state_bound(boxed, monkeypatch, tmp_path):
    r, tree = boxed
    from swarm.boxes import offload
    finished = []
    gt = {"id": "gq-two", "file": tmp_path / "gq-two.md", "cwd": tree[0], "brief": "Add another line.\n", "opts": {}, "tree": tree}

    def once(lane, task, tree, log, fresh, **kw):
        log.write_text("sandbox agent37 box-1 rc=0\nwork done\n")
        task["group_results"] = [{"id": "gq-two", "rc": 0, "log": "done"}]
        raise offload.CommitError("commit failed")

    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(r._offload, "sandbox_once", once)
    monkeypatch.setattr(r, "group_claim", lambda *a, **k: ["gq-two"])
    monkeypatch.setattr(r, "group_open", lambda *a, **k: [gt])
    monkeypatch.setattr(r, "group_finish", lambda *a, **k: finished.append((a, k)) or ["gq-two"])
    monkeypatch.setattr(r._box_group, "group_finish", lambda *a, **k: finished.append((a, k)) or ["gq-two"])
    monkeypatch.setattr(r, "note", lambda *a, **k: None)
    monkeypatch.setattr(r._worker, "note", lambda *a, **k: None)
    task = {"id": "fix-1", "cwd": tree[0], "brief": "Fix the parser bug in a.txt and commit.\n", "opts": {}}
    got = r.offload("free", task, tree, task["brief"], 60)
    assert got[0] == "fail commit" and got[2] == "fix-1.free.log"
    assert finished and finished[0][0][3] == "agent37" and finished[0][0][2] == [{"id": "gq-two", "rc": 0, "log": "done"}]


def test_an_urgent_brief_still_spills_when_the_ssh_pool_is_full(boxed, monkeypatch):
    r, tree = boxed
    from swarm.boxes import offload as boxes
    calls = []

    class Snap:
        def cleanup(self): pass

    def full(*a, **k):
        raise r.sandbox_ssh.BoxFull("ssh box acquire failed: jobctl: no free user in swarm")

    def create(*a, **k):
        calls.append(a); raise RuntimeError("no agent37 in this test")

    monkeypatch.setattr(r, "reset_tree", lambda *a, **k: None)
    monkeypatch.setattr(r._execute, "reset_tree", lambda *a, **k: None)
    monkeypatch.setattr(r, "write_settings", lambda *a, **k: None)
    monkeypatch.setattr(r._worker, "write_settings", lambda *a, **k: None)
    monkeypatch.setattr(r, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(r.claim, "brief_private", lambda *a, **k: False)
    monkeypatch.setattr(boxes.job, "prepare", lambda *a, **k: {"snap": Snap()})
    monkeypatch.setattr(boxes.mirror, "manifest", lambda ssh: {})
    monkeypatch.setattr(boxes.mirror, "lane_may", lambda lane: False)
    monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(r.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "take_slot", lambda: True)
    monkeypatch.setattr(r.sandbox_ssh, "release_slot", lambda: None)
    monkeypatch.setattr(r.sandbox_ssh, "create", full)
    monkeypatch.setattr(boxes.A37_SLOTS, "_max", lambda: 1)
    monkeypatch.setattr(boxes.agent37, "box_type", lambda *a, **k: "vm")
    monkeypatch.setattr(boxes.agent37, "create", create)
    task = {"id": "fix-urgent", "cwd": tree[0], "brief": "Fix the parser bug in a.txt and commit.\n", "opts": {"priority": "9"}}
    assert r.offload("free", task, tree, task["brief"], 60) is None
    assert calls, "priority 8 up must remain urgent when offload builds the box task"


@pytest.mark.parametrize("where, result", [("sandbox", "fail sandbox"), ("sandbox-or-local", None)])
def test_a_failed_sandbox_job_runs_on_the_host_only_if_the_brief_allows_it(boxed, monkeypatch, where, result):
    r, tree = boxed
    def once(*a, **kw):
        raise RuntimeError("box died")

    monkeypatch.setattr(r, "sandbox_once", once)
    monkeypatch.setattr(r._offload, "sandbox_once", once)
    monkeypatch.setattr(r.recipient, "run_notice", lambda *a, **k: None)
    task = {"id": "sbx-1", "cwd": tree[0], "brief": "b\n", "opts": {"where": where, "run": "true"}}
    got = r.sandbox_run("free", task, tree, tree[0])
    assert (got and got[0]) == result


def test_a_key_the_job_wrote_is_found_in_commits_and_untracked_files(swarm_stack, tmp_path):
    r = swarm_stack({}).load("run")
    repo = mkrepo(tmp_path / "repo")
    tree = (str(repo), str(repo), "main", git(repo, "rev-parse", "HEAD"))
    assert not r.key_in_tree(tree, "sk-test-123")
    (repo / "note.txt").write_text("sk-test-123\n")
    assert r.key_in_tree(tree, "sk-test-123"), "untracked"
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add")
    git(repo, "rm", "-q", "note.txt")
    git(repo, "commit", "-qm", "remove again")
    assert r.key_in_tree(tree, "sk-test-123"), "still in history"


def test_a_pool_key_is_scrubbed_from_the_job_log_and_a_key_in_the_diff_fails_and_resets_the_branch(swarm_stack, fake_bin, tmp_path):
    from fixtures_retry import boot, fake_opencode, put_brief, rows_for, worker_once
    key = "zz-pool-secret-0123456789"
    kf = tmp_path / "key"; kf.write_text(key)
    st = swarm_stack({"keyed": lane(tool="opencode", model="test/a", gateway="g", cap=1, key=str(kf), base_url="http://127.0.0.1:9/v1")})
    root, run = boot(st, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD")
    fake_opencode(fake_bin, f'echo "printed {key}"\necho "{key}" > leak.txt\ngit add leak.txt\ngit -c user.name=t -c user.email=t@t commit -qm "add leak"\necho ok\n')
    put_brief(root / "queue", "t-key", repo, "Fix the bug in foo.py and commit it.")
    worker_once(run, root, "keyed")
    log = (root / "out" / "t-key.keyed.log").read_text()
    assert key not in log and "***" in log, log
    rows = rows_for(run, "t-key")
    assert any(c[3] == "fail key-in-diff" for c in rows), rows
    wt = root / "work" / "t-key"
    if wt.exists():
        assert git(wt, "rev-parse", "HEAD") == base, "the branch is reset to base"
        assert not (wt / "leak.txt").exists()
    else:
        assert "lane/t-key-swarm" not in git(repo, "branch", "--list", "lane/t-key-swarm"), "the emptied branch is removed, never left holding the key"


def test_a_lane_whose_key_may_not_leave_the_host_is_never_sent_to_a_box(boxed, monkeypatch):
    r, tree = boxed
    monkeypatch.setitem(r.R, "lanes", {"free": lane(key="/nonexistent", offload_key=False)})
    monkeypatch.setattr(r, "sandbox_once", lambda *a, **k: pytest.fail("the job reached a box"))
    monkeypatch.setattr(r._offload, "sandbox_once", lambda *a, **k: pytest.fail("the job reached a box"))
    assert _offload(r, tree) is None


def test_pinned_only_lane_takes_only_pinned_briefs_and_any_picks_healthy_lane(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"pin": lane(model="p/m", gateway="p", cap=1, pinned_only=True), "free": lane(model="f/m", gateway="f", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    repo = mkrepo(tmp_path / "repo")
    f_any = st.root / "queue" / "any-1.md"
    f_any.write_text(f"cwd: {repo}\nlane: any\nDo it.\n")
    os.utime(f_any, (time.time() - 60,) * 2)
    assert r.take("pin") is None and r.take("free")["id"] == "any-1"
    r.running.clear()
    f_pin = st.root / "queue" / "pin-1.md"
    f_pin.write_text(f"cwd: {repo}\nlane: pin\nDo it.\n")
    os.utime(f_pin, (time.time() - 60,) * 2)
    assert r.take("pin")["id"] == "pin-1"


def test_offload_why_triggers_on_boxes_only_load_and_host_jobs(swarm_stack, monkeypatch):
    st = swarm_stack({"bo": lane(boxes_only=True), "gw": lane(via_gateway=True), "norm": lane()},
                     tick={"offload_load": 2.0, "offload_jobs": 2, "daily_usd": 10})
    r = st.load("run")
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r, "host_jobs_max", lambda: 5)
    monkeypatch.setattr(r._offload, "host_jobs_max", lambda: 5)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    r.HOST.clear()
    assert r.offload_why("gw") == "" and r.offload_why("bo") == "boxes-only lane" and r.offload_why("norm") == ""
    monkeypatch.setattr(os, "getloadavg", lambda: (5.0, 5.0, 5.0))
    assert r.offload_why("norm") == "load"
    monkeypatch.setattr(os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    r.HOST.update({"a", "b"})
    assert r.offload_why("norm") == "host jobs"
    r.HOST.clear()


def test_box_block_reason_names_the_cli_or_key_that_blocks_the_box(swarm_stack):
    st = swarm_stack({"dev": lane(tool="devin", model="swe-2-1-max"), "cl": lane(tool="claude", model="haiku"),
                      "sub": lane(tool="subq", model=None), "keyed": lane(key="/nonexistent", base_url="https://api.example.test", offload_key=False),
                      "gw": lane(via_gateway=True), "ok": lane(model="f/m")})
    r = st.load("run")
    assert r.box_block_reason("dev") == "lane cannot run on box: devin CLI stays on this host"
    assert r.box_block_reason("cl") == "lane cannot run on box: claude CLI needs sign-in"
    assert r.box_block_reason("sub") == "lane cannot run on box: subq has no box support"
    assert r.box_block_reason("keyed") == "lane cannot run on box: lane key stays on host"
    assert r.box_block_reason("gw") == "lane cannot run on box: local gateway"
    assert r.box_block_reason("ok") == ""


def test_devin_leaves_any_work_to_a_box_capable_lane(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"dev": lane(tool="devin", model="swe-2-1-max", gateway="d", cap=1), "boxer": lane(model="f/m", gateway="g", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r.sandbox_a37, "key", lambda: "k")
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    slot = [True]
    monkeypatch.setattr(r, "box_slot_free", lambda: slot[0])
    monkeypatch.setattr(r._offload, "box_slot_free", lambda: slot[0])
    repo = mkrepo(tmp_path / "repo")
    body = "Fix a.txt and commit.\n"
    f = st.root / "queue" / "fix-boxfirst.md"
    f.write_text(f"cwd: {repo}\nlane: any\n{body}")
    os.utime(f, (time.time() - 60,) * 2)
    ask = ("dev", "fix-boxfirst", "any", str(repo), body, {}, False, 1, 60)
    assert r.lane_refuses_brief(*ask) == "box first"
    assert r.take("dev") is None and r.refuse_why.get("dev") == "box first"
    assert r.lane_refuses_brief(*ask[:-1], 600) == "box first", "a box-capable lane is still placement, not a timed host fallback"
    assert r.lane_refuses_brief("dev", "fix-host", "any", str(repo), body, {"where": "host"}, False, 1, 60) == "", "a host-only brief is not deferred"
    r.pools.active["boxer"] = 1
    assert r.lane_refuses_brief(*ask) == "", "an idle lane does not wait for a full one"
    r.pools.active["boxer"] = 0
    slot[0] = False
    assert r.lane_refuses_brief(*ask) == "box first", "a full box is a wait, not a host fallback"
    assert r.take("dev") is None
    r.running.clear()
    assert r.lane_refuses_brief("dev", "pin-dev", "dev", str(repo), body, {}, False, 1, 60) == "", "lane: devin pins are unchanged"


def test_devin_takes_any_work_when_no_box_capable_lane_exists(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"dev": lane(tool="devin", model="swe-2-1-max", gateway="d", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r.sandbox_a37, "key", lambda: "k")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    repo = mkrepo(tmp_path / "repo")
    body = "Fix a.txt and commit.\n"
    f = st.root / "queue" / "fix-no-boxer.md"
    f.write_text(f"cwd: {repo}\nlane: any\n{body}")
    os.utime(f, (time.time() - 60,) * 2)
    assert r.take("dev")["id"] == "fix-no-boxer"


def test_an_api_lane_does_not_take_a_verdictless_review_retry(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("x = 1\n")
    git(repo, "add", "a.py")
    git(repo, "commit", "-qm", "add a.py")
    st = swarm_stack({"hamster": lane(tool="hamster", model="h/m", gateway="h", cap=1), "free": lane(model="f/m", gateway="g", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    body = f"Independent review of commits {base[:10]}..HEAD in this repo.\n"
    f = st.root / "queue" / "rv-x-retry.md"
    f.write_text(f"cwd: {repo}\nlane: any\n{body}")
    os.utime(f, (time.time() - 60,) * 2)
    assert r.lane_refuses_brief("hamster", "rv-x-retry", "any", str(repo), body, {}, True, 1, 60) == "needs a lane with a checkout"
    assert r.take("hamster") is None and r.refuse_why.get("hamster") == "needs a lane with a checkout"
    assert r.lane_refuses_brief("hamster", "rv-x", "any", str(repo), body, {}, True, 1, 60) == "", "a first-run review is unchanged"
    assert r.take("free")["id"] == "rv-x-retry"


def test_put_key_delivers_only_via_key_file_and_raises_on_failure(swarm_stack, monkeypatch):
    st = swarm_stack({"k": lane(key="/nonexistent", base_url="https://api.example.test", offload_key=True)})
    r = st.load("run")
    from swarm.boxes import offload as off
    sent = []
    monkeypatch.setattr(r, "api_key", lambda *a, **k: "sk-secret-value")
    monkeypatch.setattr(r.pools, "api_key", lambda *a, **k: "sk-secret-value")
    monkeypatch.setattr(off.agent37, "put", lambda did, path, data: sent.append((did, path, data)) or True)
    off._put_key("box-1")
    assert sent == [("box-1", off.agent37.KEY_FILE, b"sk-secret-value")]
    monkeypatch.setattr(off.agent37, "put", lambda *a: False)
    with pytest.raises(RuntimeError, match="did not reach the box"):
        off._put_key("box-1")


def test_hamster_skips_any_builds_and_no_first_look_hold(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("x = 1\n")
    git(repo, "add", "a.py")
    git(repo, "commit", "-qm", "add a.py")
    st = swarm_stack(
        {
            "hamster": lane(tool="hamster", model="h/m", gateway="h", privacy="public", cap=2, keep_pins="wait"),
            "free": lane(tool="opencode", model="f/m", gateway="g", privacy="public", cap=2),
        },
        repos={"safe": [str(repo)]},
    )
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    r.running.clear()
    r.pools.active.update({k: 0 for k in r.pools.active})

    def put(name, target, body, age_s=10):
        f = st.root / "queue" / f"{name}.md"
        f.write_text(f"cwd: {repo}\nlane: {target}\n{body}")
        os.utime(f, (time.time() - age_s,) * 2)
        return f

    # 1. Fresh lane: any build : hamster skips it, free takes immediately.
    put("fix-a", "any", "Edit a.py to set x = 2.\n", age_s=10)
    assert r.take("hamster") is None, "hamster must not claim lane: any builds"
    assert r.lane_refuses_brief("free", "fix-a", "any", str(repo), "Edit a.py to set x = 2.\n", {}, False, 1, 10) == ""
    taken = r.take("free")
    assert taken and taken["id"] == "fix-a", "other lanes must not wait for hamster"
    r.running.clear()

    # 2. lane: any review with small diff: hamster claims it.
    put("rv-a", "any", f"Independent review of commits {base[:10]}..HEAD in this repo.\n", age_s=60)
    taken = r.take("hamster")
    assert taken and taken["id"] == "rv-a", "hamster must still claim lane: any reviews"
    r.running.clear()

    # 3. Explicit lane: hamster pin: free leaves it alone, hamster claims it.
    (repo / "b.py").write_text("y = 1\n")
    put("pin-a", "hamster", "Edit b.py to set y = 3.\n", age_s=60)
    assert r.take("free") is None, "explicit lane: hamster pin stays pinned"
    taken = r.take("hamster")
    assert taken and taken["id"] == "pin-a", "hamster must still claim explicit lane: hamster briefs"


@pytest.fixture
def hamster_queue(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/Owner/Repo.git")
    st = swarm_stack(
        {
            "hamster": lane(tool="hamster", model="h/m", gateway="h", privacy="public", cap=1, sandbox=True, keep_pins="wait"),
            "free": lane(tool="opencode", model="f/m", gateway="g", privacy="public", cap=1),
        },
        repos={"public": [str(repo)]},
    )
    r = st.load("run")
    from swarm.boxes import hamster
    monkeypatch.setattr(hamster, "call", lambda tool, args, *a: {"repositories": [
        {"fullName": "Owner/Repo", "cloneUrl": "https://github.com/Owner/Repo.git"}]})
    monkeypatch.setattr(hamster, "_SOURCES", {}); hamster.refresh_sources()
    return st, r, repo


def test_a_dead_vendor_never_holds_up_a_start(tmp_path, monkeypatch):
    """The scan of the queue asks once per brief while it holds the start lock: 45 folders at 10 s each stopped every start (27 Dec)."""
    from swarm.boxes import hamster
    asked, answer = [], threading.Event()
    def slow(*a): asked.append(1); answer.wait(20); raise SystemExit("hamster: HTTP 500")
    monkeypatch.setattr(hamster, "call", slow)
    monkeypatch.setattr(hamster, "_SOURCES", {"at": 0.0, "repos": []})
    t0 = time.time()
    try:
        assert [hamster.connected(str(tmp_path / str(i))) for i in range(45)] == [None] * 45
        assert time.time() - t0 < 5 and len(asked) <= 1, "nobody waits, and only one call is made"
    finally: answer.set()
    end = time.time() + 5
    while hamster._refreshing.locked() and time.time() < end: time.sleep(0.01)
    assert hamster.connected(str(tmp_path)) is None and len(asked) == 1, "a failed read is not repeated at once"


@pytest.mark.parametrize("block", ["used_up", "hold_active", "lane_stop"])
@pytest.mark.parametrize("want, age", [("any", 60), ("hamster", 660)])
def test_hamster_sandbox_blocked_leaves_any_build_to_peer(hamster_queue, monkeypatch, block, want, age):
    st, r, repo = hamster_queue
    if block == "lane_stop":
        monkeypatch.setitem(r.pools.lane_stops, "hamster", time.time() + 300)
    elif block == "used_up":
        monkeypatch.setattr(r.pools, block, lambda cfg, lane: lane == "hamster")
    else:
        monkeypatch.setattr(r.pools, block, lambda lane, now: lane == "hamster")
    body = "Edit a.txt to say done.\n"
    f = st.root / "queue" / "fix-a.md"
    f.write_text(f"cwd: {repo}\nlane: {want}\n{body}")
    os.utime(f, (time.time() - age,) * 2)
    assert r.lane_brief_mine("free", "any", "fix-a", str(repo), body, {}, False, 1, 60, False)[0]
    assert not r.lane_refuses_brief("free", "fix-a", "any", str(repo), body, {}, False, 1, 60)
    assert r.take("free")["id"] == "fix-a"


@pytest.mark.parametrize("age", [60, 660])
def test_hamster_sandbox_pin_survives_host_load(hamster_queue, monkeypatch, age):
    st, r, repo = hamster_queue
    worker = st.load("swarm.core.worker")
    monkeypatch.setattr(r, "host_hold", lambda lane: True)
    monkeypatch.setattr(r._offload, "host_hold", lambda lane: True)
    monkeypatch.setattr(r, "host_full", lambda: True)
    monkeypatch.setattr(r._offload, "host_full", lambda: True)
    r.SPACING = 30
    host_due = r.start_due["host"] = time.time() + 30
    f = st.root / "queue" / "ham926-f-1226.md"
    f.write_text(f"cwd: {repo}\nlane: hamster\nFind a small defect, fix it and run tests.\n")
    os.utime(f, (time.time() - age,) * 2)
    assert r.take("free") is None
    assert "lane: hamster" in f.read_text()
    task = worker._claim("hamster", "h")
    assert task and task["id"] == f.stem
    assert "lane: hamster" in task["file"].read_text()
    assert r.start_due["host"] == host_due
    assert r.start_due["h"] > time.time()


def test_hamster_sandbox_takes_public_connected_any_build_under_host_load(hamster_queue, monkeypatch):
    st, r, repo = hamster_queue
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: True)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: True)
    monkeypatch.setattr(r, "host_busy", lambda: True)
    monkeypatch.setattr(r._offload, "host_busy", lambda: True)
    monkeypatch.setattr(r, "host_full", lambda: True)
    monkeypatch.setattr(r._offload, "host_full", lambda: True)
    body = "Edit a.txt to say done and run the full test suite.\n"
    f = st.root / "queue" / "fix-a.md"
    f.write_text(f"cwd: {repo}\nlane: any\n{body}")
    os.utime(f, (time.time() - 60,) * 2)
    assert r.lane_refuses_brief("hamster", "fix-a", "any", str(repo), body, {}, False, 1, 60) == "", "host load must not hold a sandbox hamster build"
    assert r.take("free") is None, "another lane must leave a hamster sandbox build while hamster has a free slot"
    taken = r.take("hamster")
    assert taken and taken["id"] == "fix-a", "hamster must take the public connected any build first"
    assert not taken["opts"].get("edit"), "sandbox builds do not need the named-files/bad-words edit path"
    assert r.take("free") is None
    for t in (st.root / "taken").glob("*.md"): t.unlink()
    r.running.clear(); r.pools.active.update({k: 0 for k in r.pools.active})
    r.SPACING = 0; r.pools.look_after.clear(); r.start_due.clear()
    f2 = st.root / "queue" / "fix-b.md"
    f2.write_text(f"cwd: {repo}\nlane: any\n{body}")
    os.utime(f2, (time.time() - 60,) * 2)
    w = st.load("swarm.core.worker")
    task = w._claim("hamster", "h")
    assert task and task["id"] == "fix-b", "a load-held host must not stop a sandbox hamster start"


def test_hamster_sandbox_leaves_private_unowned_and_unconnected_builds_alone(swarm_stack, tmp_path, monkeypatch):
    from swarm.boxes import hamster
    cases = [("priv", {"private": None}, "Owner/Repo", "Edit a.txt.\n"),
             ("unowned", {"unowned": ["repo"]}, "Owner/Repo", "Edit a.txt.\n"),
             ("unconn", {}, "Other/Thing", "Edit a.txt.\n")]
    for name, repos, full, body in cases:
        repo = mkrepo(tmp_path / name)
        git(repo, "remote", "add", "origin", "https://github.com/Owner/Repo.git")
        rp = {"public": [str(repo)]}
        for k, v in repos.items(): rp[k] = [str(repo)] if v is None else v
        st = swarm_stack(
            {
                "hamster": lane(tool="hamster", model="h/m", gateway="h", privacy="public", cap=1, sandbox=True),
                "free": lane(tool="opencode", model="f/m", gateway="g", privacy="any", cap=1),
            },
            repos=rp,
        )
        r = st.load("run")
        monkeypatch.setattr(hamster, "call", lambda tool, args, *a, full=full: {"repositories": [
            {"fullName": full, "cloneUrl": "https://github.com/" + full + ".git"}]})
        monkeypatch.setattr(hamster, "_SOURCES", {}); hamster.refresh_sources()
        monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
        monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
        f = st.root / "queue" / f"fix-{name}.md"
        f.write_text(f"cwd: {repo}\nlane: any\n{body}")
        os.utime(f, (time.time() - 60,) * 2)
        assert r.take("hamster") is None, f"{name} build must not go to hamster"
        taken = r.take("free")
        assert taken and taken["id"] == f"fix-{name}", f"{name} build must stay available to other lanes"


def test_hamster_sandbox_off_leaves_any_builds_alone(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/Owner/Repo.git")
    st = swarm_stack(
        {"hamster": lane(tool="hamster", model="h/m", gateway="h", privacy="public", cap=1),
         "free": lane(tool="opencode", model="f/m", gateway="g", privacy="public", cap=1)},
        repos={"public": [str(repo)]},
    )
    r = st.load("run")
    from swarm.boxes import hamster
    monkeypatch.setattr(hamster, "call", lambda tool, args, *a: {"repositories": [
        {"fullName": "Owner/Repo", "cloneUrl": "https://github.com/Owner/Repo.git"}]})
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    f = st.root / "queue" / "fix-a.md"
    f.write_text(f"cwd: {repo}\nlane: any\nEdit a.txt.\n")
    os.utime(f, (time.time() - 60,) * 2)
    assert r.take("hamster") is None, "sandbox off keeps hamster off any builds"
    assert r.take("free")["id"] == "fix-a"


def test_static_queue_watchdog_posts_the_gate_holding_it_not_just_an_alert(tmp_path, monkeypatch):
    import types
    from swarm.core import queue as core_queue
    root = tmp_path
    (root / "queue").mkdir(); (root / "live").mkdir()
    f = root / "queue" / "old-brief.md"
    f.write_text("cwd: /tmp\nlane: free\nDo it.\n")
    now = time.time()
    os.utime(f, (now - 50 * 60,) * 2)
    monkeypatch.setattr(core_queue._config, "site", lambda k: "launcher")
    posted = []
    env = types.SimpleNamespace(
        ROOT=root,
        sw=types.SimpleNamespace(pinned_stalls=lambda **k: [], load=lambda: {},
                                 queue_waits_line=lambda r, hold="": "queue waits: 3 on lane caps" if hold.startswith("held:") else "",
                                 host_hold_line=lambda c, r, n: "held: host load 9, boxes 2/49 busy"),
        jload=lambda p, d: {"free": {"why": "held: provider", "since": now - 120}},
        post=lambda st, to, text, key=None: (posted.append((to, text, key)), st.setdefault("posted", []).append(key), True)[2],
    )
    st = {}
    out = core_queue.pinned_watchdog(st, now=now, env=env)
    assert out == "stalls posted: queue-static" and posted, out
    to, text, key = posted[0]
    assert to == "launcher" and key.startswith("stalled-queue-old-brief-")
    assert "queue static 50 min" in text and "1 queued" in text and "diagnosis:" in text
    assert "queue waits: 3 on lane caps" in text and "held: host load 9" in text and "idle lanes: free held: provider 2m" in text
    assert core_queue.pinned_watchdog(st, now=now, env=env) == ""
    (root / "live" / "new.start").write_text("x\n")   # a start just happened: queue is not static
    assert core_queue.pinned_watchdog({}, now=now, env=env) == ""

def test_static_queue_watchdog_posts_again_after_a_new_start(tmp_path, monkeypatch):
    import types
    from swarm.core import queue as core_queue
    root = tmp_path
    (root / "queue").mkdir(); (root / "live").mkdir(); (root / "taken").mkdir()
    f = root / "queue" / "old-brief.md"
    f.write_text("cwd: /tmp\nlane: free\nDo it.\n")
    now = time.time()
    os.utime(f, (now - 50 * 60,) * 2)
    monkeypatch.setattr(core_queue._config, "site", lambda k: "launcher")
    posted = []
    env = types.SimpleNamespace(
        ROOT=root,
        sw=types.SimpleNamespace(pinned_stalls=lambda **k: [], load=lambda: {},
                                 queue_waits_line=lambda r: "", host_hold_line=lambda c, r, n: ""),
        jload=lambda p, d: {},
        post=lambda st, to, text, key=None: (posted.append(key), st.setdefault("posted", []).append(key), True)[2],
    )
    st = {}
    assert core_queue.pinned_watchdog(st, now=now, env=env) == "stalls posted: queue-static"
    started = root / "live" / "new-job.start"
    started.write_text("x\n"); os.utime(started, (now - 50 * 60, now))
    assert core_queue.pinned_watchdog(st, now=now + 3 * 3600, env=env) == "stalls posted: queue-static"
    assert len(posted) == 2 and posted[0] != posted[1]

def test_static_queue_watchdog_skips_entries_that_vanished(tmp_path, monkeypatch):
    import types
    from swarm.core import queue as core_queue
    root = tmp_path
    (root / "queue").mkdir(); (root / "live").mkdir(); (root / "taken").mkdir()
    f = root / "queue" / "old-brief.md"
    f.write_text("cwd: /tmp\nlane: free\nDo it.\n")
    now = time.time()
    os.utime(f, (now - 50 * 60,) * 2)
    (root / "queue" / "gone.md").symlink_to(root / "queue" / "missing.md")
    (root / "taken" / "gone.md").symlink_to(root / "taken" / "missing.md")
    monkeypatch.setattr(core_queue._config, "site", lambda k: "launcher")
    posted = []
    env = types.SimpleNamespace(
        ROOT=root,
        sw=types.SimpleNamespace(pinned_stalls=lambda **k: [], load=lambda: {},
                                 queue_waits_line=lambda r: "", host_hold_line=lambda c, r, n: ""),
        jload=lambda p, d: {},
        post=lambda st, to, text, key=None: (posted.append(key), st.setdefault("posted", []).append(key), True)[2],
    )
    assert core_queue.pinned_watchdog({}, now=now, env=env) == "stalls posted: queue-static"
    assert len(posted) == 1

def test_provider_starts_are_spaced_never_burst(swarm_stack, monkeypatch):
    st = swarm_stack({k: lane(gateway="g", cap=2) for k in ("a", "b")}, schedule={"total": 8})
    r, worker = st.load("run"), st.load("swarm.core.worker")
    r.SPACING = 30
    r.pools.look_after.clear(); r.start_due.clear(); r.pools.lane_stops.clear(); r.pools.paused.clear(); r.pools.gated.clear()
    monkeypatch.setattr(r, "host_hold", lambda l: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda l: False); monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r, "paid_halted", lambda l: False); monkeypatch.setattr(r, "live_ok", lambda l: True)
    monkeypatch.setattr(r, "take", lambda l, sbx_only=False: {"id": f"t-{l}", "opts": {}})
    monkeypatch.setattr(r.claim, "take", lambda l, sbx_only=False: {"id": f"t-{l}", "opts": {}})
    now = time.time()
    assert worker._claim("a", "g")
    assert r.start_due["g"] > now + 20
    assert worker._claim("b", "g") is None, "a second start on the same provider ignored the spacing"
    r.start_due["g"] = time.time() - 1
    assert worker._claim("b", "g")

    slept = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    r.start_due["g"] = time.time() + 5
    assert worker._ready("a", "g") is False, "_ready started a job inside the provider gap"
    assert len(slept) == 1 and 0 < slept[0] <= 5


def test_ssh_box_offload_event_is_counted_and_shown_as_a_box(tmp_path, capsys):
    """An ssh box job writes 'offloaded to ssh'; the sweep offload count and job show still treat it as a box job."""
    import types
    from swarm.addons import views
    from swarm.core import scheduler
    root = tmp_path
    (root / "STATUS.tsv").write_text("12:00Z\tfree\tj1\toffloaded to ssh\tbox full retry\t2026-12-25T12:00Z\n")
    views.job_show(root, "j1", "taken", None, {"lane": "asked"}, lambda *a: "")
    out = capsys.readouterr().out
    assert "moved: asked lane asked, ran lane free, box (ssh): box full retry" in out, out
    rows = [["t", "free", "j1", "offloaded to ssh", "why", "5s"],
            ["t", "free", "j2", "offloaded to agent37", "why", "5s"],
            ["t", "free", "j3", "start", "", "5s"]]
    env = types.SimpleNamespace(ROOT=root, sr=types.SimpleNamespace(status_rows=lambda *a, **k: rows))
    assert scheduler.sweep_offload_count(time.time(), env=env) == 2


@pytest.mark.parametrize("why, words", [("private", "brief is private"), ("denied", "repo denied on box"), ("down", "ssh box unavailable")])
def test_an_ssh_only_brief_with_no_usable_box_names_the_reason(repo, monkeypatch, why, words):
    """An ssh_only job with an empty provider order said 'no free slot' and requeued forever; it must name why and never reach Agent37."""
    from swarm.boxes import offload
    repo_dir, run = repo
    tree = (str(repo_dir), str(repo_dir), "lane/x-swarm", git(repo_dir, "rev-parse", "HEAD"))
    monkeypatch.setattr(run, "reset_tree", lambda *a, **k: None)
    monkeypatch.setattr(run._execute, "reset_tree", lambda *a, **k: None)
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: why != "down")
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda p: why != "denied")
    monkeypatch.setattr(run, "brief_private", lambda *a, **k: why == "private")
    monkeypatch.setattr(run.claim, "brief_private", lambda *a, **k: why == "private")
    monkeypatch.setattr(offload.agent37, "create", lambda *a, **k: pytest.fail("an ssh-only brief went to Agent37"))
    task = {"id": "priv-sp", "cwd": str(repo_dir), "brief": f"Read {repo_dir}\n", "opts": {"ssh_only": True, "run": "true"}}
    with pytest.raises(offload.SshBusy, match=words):
        offload.sandbox_once("free", task, tree, repo_dir / "x.log", False, timeout=60)


def test_a_private_brief_goes_to_the_ssh_box_only_from_a_lane_that_reads_private_code(repo, monkeypatch):
    repo_dir, run = repo
    from swarm.boxes import mirror, offload
    monkeypatch.setattr(mirror, "lane_may", lambda lane: lane == "priv")
    body = "privacy: private\nFix f.\n"
    assert run.host_need("fix-p", str(repo_dir), body, {"where": "host"}, "priv") == "", "a private-capable lane may take the brief to the box"
    assert run.host_need("fix-q", str(repo_dir), body, {"where": "host"}, "pub") == "private brief", "a public-only lane keeps a private brief on the host"
    task = {"id": "fix-p", "cwd": str(repo_dir), "brief": body, "opts": {"privacy": "private"}}
    assert offload.box_private_ok("priv", task) and not offload.box_private_ok("pub", task)
    assert offload.box_private_ok("pub", {"id": "fix-r", "cwd": str(repo_dir), "brief": "Fix f.\n", "opts": {}}), "a public brief is not private"


def test_a_new_home_output_is_written_under_the_box_home_and_comes_back_clean(repo):
    import io, tarfile
    repo_dir, run = repo
    from swarm.boxes import offload
    home = repo_dir.parent; new = home / "priv_reports" / "r.md"
    task = {"id": "fix-w", "cwd": str(repo_dir), "brief": f"Write the report to {new}.\n"}
    writes = run.write_targets(task, (str(repo_dir), str(repo_dir), None, None))
    assert writes == {str(new): "priv_reports/r.md"}, writes
    assert run.box_brief(task["brief"], [], str(repo_dir), writes) == "Write the report to ~/priv_reports/r.md.\n"
    assert run.write_targets(dict(task, id="rv-w"), (str(repo_dir), str(repo_dir), None, None)) == {}, "a read-only review never writes to the box"
    secret = home / "secrets" / "out.md"; dot = home / ".config" / "out.md"; repo_out = repo_dir / "out.md"
    for p in (secret, dot, repo_out):
        assert run.write_targets({"id": "fix-w", "cwd": str(repo_dir), "brief": f"Write {p}.\n"}, (str(repo_dir), str(repo_dir), None, None)) == {}, p

    def tar_of(name, data):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            info = tarfile.TarInfo(name); info.size = len(data); tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()
    offload.land_writes("free", {"id": "fix-w"}, tar_of("priv_reports/r.md", b"report\n"), writes)
    assert new.read_text() == "report\n"
    new.write_text("edited on host"); offload.land_writes("free", {"id": "fix-w"}, tar_of("priv_reports/r.md", b"box copy\n"), writes)
    assert new.read_text() == "edited on host", "a host file that changed since the job started is never overwritten"
    back = {str(secret): "secrets/out.md", str(dot): ".config/out.md"}
    offload.land_writes("free", {"id": "fix-w"}, tar_of("secrets/out.md", b"x"), back)
    assert not secret.exists() and not dot.exists(), "secret and dot-directory paths never take a box file"
    keyed = tar_of("priv_reports/r.md", b"token sk-KEYVALUE123")
    assert offload._tar_has_secret(keyed, ["sk-KEYVALUE123"]), "a returned write holding a key is caught by the key check before any host write"

def test_host_pins_take_the_session_tool_and_private_reports_folder_from_config(repo, monkeypatch):
    repo_dir, run = repo
    from swarm.core import settings
    monkeypatch.setitem(settings.SETTINGS, "site.session_cli", ("/usr/bin/mytool", ""))
    monkeypatch.setitem(settings.SETTINGS, "site.priv_reports", ("~/.swarm/my_private_notes", ""))
    assert run.host_tool_hit("Run mytool status now.")
    home = repo_dir.parent
    p = home / "my_private_notes" / "report.md"; p.parent.mkdir(); p.write_text("plain\n")
    assert not run.box_ships_file(p)
    monkeypatch.setitem(settings.SETTINGS, "site.session_cli", ("", "")); monkeypatch.setitem(settings.SETTINGS, "site.priv_reports", ("", ""))
    assert run.host_tool_hit("Run crss status now.") and not run.host_tool_hit("Run mytool status now."), "nothing configured: the built-in names still count"
    q = home / "priv_reports" / "report.md"; q.parent.mkdir(exist_ok=True); q.write_text("plain\n")
    assert not run.box_ships_file(q)


def test_parked_hard_pins_are_named(tmp_path):
    (tmp_path / "queue").mkdir()
    for name, lane, age in (("dev", "devin", 900), ("only", "solo", 900), ("moves", "other", 900), ("fresh", "devin", 60), ("free", "any", 900)):
        p = tmp_path / "queue" / f"{name}.md"
        p.write_text(f"cwd: /tmp\nlane: {lane}\ndo it\n")
        os.utime(p, (time.time() - age,) * 2)
    lanes = {"devin": {"cap": 0, "keep_pins": "always"}, "solo": {"cap": 0, "pinned_only": True}, "other": {"cap": 0}}
    got = cli.parked_pins({"lanes": lanes}, root=tmp_path)
    assert [(i, lane) for i, lane, _ in got] == [("dev", "devin"), ("only", "solo")]
    assert cli.parked_pins({"lanes": {k: {**v, "cap": 1} for k, v in lanes.items()}}, root=tmp_path) == []


def test_a_guard_failure_written_twice_counts_once():
    row = lambda ev: ["t", "fw", "job", ev]
    rows = [row("start"), row("fail priv-report-in-diff"), row("fail priv-report-in-diff")]
    assert history.counts(rows, "fw")["fail"] == 1
    assert history.counts(rows + rows, "fw")["fail"] == 2, "a second run counts again"


def test_zero_cap_reason_is_current(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path, raising=False)
    (tmp_path / "POOL_TUNE.tsv").write_text("at\tlane\tfrom\tto\treason\nt1\tfw\t3\t0\told reason\nt2\tfw\t0\t2\tback\n")
    assert cli.lane_why("fw", {"cap": 0}, bounds=[0, 8]) == "cap 0"
    assert cli.lane_why("fw", {"cap": 0}, bounds=[0, 0]) == "off (bounds 0)"


def test_a_spent_or_host_held_lane_lends_its_idle_spare(swarm_stack, monkeypatch):
    lanes = {"a": lane(tool="opencode", model="m/a", gateway="ga", cap=4),
             "k": lane(tool="opencode", model="m/k", gateway="gk", cap=4)}
    st = swarm_stack(lanes, schedule={"total": 8}, bounds={"a": [0, 8], "k": [0, 8]})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r.claim, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "devin_ok", lambda lane=None: True)
    monkeypatch.setattr(r._offload, "devin_ok", lambda lane=None: True)
    r.pools.active.update({"a": 4, "k": 0})
    r.pools.cap.update({"a": 4, "k": 4})

    # quota spent: lane k cannot start a brief, so its idle spare must be lent, not kept for it
    monkeypatch.setattr(r.pools, "used_up", lambda M, k=None: k == "k")
    assert r.wants_slot("k", time.time()) is False, "a quota-spent lane wants no slot"
    assert r.slot_cap("a") == 8, "the healthy lane borrows the spent lane's idle spare"

    # host-load hold stops k from starting host work the same way
    monkeypatch.setattr(r.pools, "used_up", lambda M, k=None: False)
    monkeypatch.setattr(r, "host_hold", lambda l: l == "k")
    monkeypatch.setattr(r._offload, "host_hold", lambda l: l == "k")
    assert r.wants_slot("k", time.time()) is False, "a host-load-held lane wants no slot"
    assert r.slot_cap("a") == 8, "the healthy lane borrows the held lane's idle spare while it cannot start"

    # the moment k can start again its share goes back
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda l: False)
    assert r.wants_slot("k", time.time()) is True
    assert r.slot_cap("a") == 4, "the spare goes back to its owner as soon as it may start work again"


def test_a_no_git_scan_runs_on_the_ssh_box_and_brings_its_output_back(boxed, monkeypatch):
    import io, tarfile
    from swarm.boxes import offload
    run, tree = boxed
    repo_dir = pathlib.Path(tree[0])
    home = repo_dir.parent; monkeypatch.setenv("HOME", str(home))
    work = home / ".sessions" / "scan-a" / "work"; (work / "out").mkdir(parents=True)
    a = work / "a-001.txt"; a.write_text("alpha\nbeta\n")
    out = work / "out" / "x.tsv"
    brief = f"Read every line of these files: {a}\nWrite {out}\n"
    task = {"id": "rfd-agentref-1", "cwd": str(work), "brief": brief, "opts": {"output": str(out)}}
    assert run.host_only_reason(task["id"], task["opts"], str(work), brief) is None
    assert run.host_file_brief(task) is False
    assert run.host_need(task["id"], str(work), brief, task["opts"]) == ""
    assert run.done_reports_named(brief, cwd=str(work)) == [str(a.resolve())]
    writes = run.write_targets(task)
    assert writes == {str(out.resolve()): str(out.resolve().relative_to(home.resolve()))}
    shown = run.box_brief(brief, [str(a.resolve())], "", writes, cwd=str(work))
    assert f"Read every line of these files: {run.box_report(str(a.resolve()))}" in shown and "~/" in shown and str(out) not in shown
    monkeypatch.setattr(run, "offload_why", lambda *a: "test")
    monkeypatch.setattr(run._offload, "offload_why", lambda *a: "test")
    monkeypatch.setattr(run, "paused", {})
    monkeypatch.setattr(run, "api_key", lambda *a, **k: "k")
    monkeypatch.setattr(run.pools, "api_key", lambda *a, **k: "k")
    monkeypatch.setattr(run.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_a37, "opencode_cmd", lambda *a, **k: "cmd")
    monkeypatch.setattr(run.A37_SLOTS, "free", lambda: True)
    seen = {}
    def fake_once(lane, t, tree, log, fresh, **kw):
        seen.update(tree=tree, files=list(t.get("box_files") or []), writes=dict(t.get("box_writes") or {}), opts=dict(t.get("opts") or {}))
        assert git(tree[1], "rev-parse", "--is-inside-work-tree") == "true"
        assert git(tree[1], "ls-files") == ""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            rel = writes[str(out.resolve())]; data = b"alpha\t1\n"
            info = tarfile.TarInfo(rel); info.size = len(data); tf.addfile(info, io.BytesIO(data))
        data = buf.getvalue()
        offload.land_writes(lane, t, data, t.get("box_writes") or {})
        return "ok", "ok", data
    monkeypatch.setattr(run, "sandbox_once", fake_once)
    monkeypatch.setattr(run._offload, "sandbox_once", fake_once)
    monkeypatch.setattr(offload, "sandbox_once", fake_once)
    got = run.offload("free", task, None, brief, 60)
    assert got and got[0] == "ok", (got, task.get("host_reason"))
    assert seen["files"] == [str(a.resolve())] and seen["writes"] == writes
    assert seen["opts"].get("ssh_only") is True
    assert out.read_text() == "alpha\t1\n"


def test_a_refill_row_brief_is_box_eligible_and_its_report_comes_back_to_the_same_path(repo, monkeypatch):
    import io, tarfile
    from types import SimpleNamespace
    from swarm.boxes import offload
    from swarm.core import brief as B, refill
    repo_dir, run = repo
    home = repo_dir.parent
    ledger = home / "state" / "ledger"; ledger.mkdir(parents=True)
    row = "7 | 12-26 | check the branch | owner-a | us | OPEN |  | next: check branch"
    text = refill.brief(SimpleNamespace(LEDGER=ledger), "7", "check the branch", "owner-a", "1227", row)
    out = ledger / "refill" / "7.md"
    task = {"id": "refill-7-1227", "cwd": str(ledger), "brief": text, "opts": {"output": str(out), "privacy": "private", "frame": "scan"}}
    assert "\nwhere: host\n" not in text and row in text
    _headers, body = B.parse_headers(text)
    assert run.host_only_reason(task["id"], task["opts"], str(ledger), body) is None
    writes = run.write_targets(task)
    assert writes == {str(out): str(out.relative_to(home))}
    shown = run.box_brief(text, [], "", writes, cwd=str(ledger))
    assert "~/state/ledger/refill/7.md" in shown and str(out) not in shown, shown
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"CLOSE: sha:abc1234\n"; info = tarfile.TarInfo(writes[str(out)]); info.size = len(data); tf.addfile(info, io.BytesIO(data))
    offload.land_writes("any", task, buf.getvalue(), writes)
    assert out.read_text() == "CLOSE: sha:abc1234\n"


def test_a_refill_row_naming_read_only_host_files_passes_intake_and_ships_them(repo):
    from types import SimpleNamespace
    from swarm.core import refill
    repo_dir, run = repo
    home = repo_dir.parent
    ledger = home / "state" / "ledger"; ledger.mkdir(parents=True)
    peerbox = home / ".sessions" / "swarm-peerbox"; peerbox.mkdir(parents=True)
    scan = peerbox / "scan-slices.py"; scan.write_text("print('scan')\n")
    brief_file = peerbox / "BRIEF.md"; brief_file.write_text("scan the slices\n")
    folder = "~/" + peerbox.relative_to(home).as_posix()
    row = f"7 | 12-26 | peerbox scan | owner-a | us | OPEN |  | next: inspect {folder}/scan-slices.py and {folder}/BRIEF.md"
    text = refill.brief(SimpleNamespace(LEDGER=ledger), "7", "peerbox scan", "owner-a", "1227", row)
    assert "\nwhere: host\n" not in text
    from swarm.core import brief as B
    assert B.problems(text) == []
    _headers, body = B.parse_headers(text)
    task = {"id": "refill-7-1227", "cwd": str(ledger), "brief": text, "opts": {"output": str(ledger / "refill" / "7.md"), "privacy": "private"}}
    assert run.host_only_reason(task["id"], task["opts"], str(ledger), body) is None
    files = run.done_reports_named(body, cwd=str(ledger))
    assert files == [str(scan.resolve()), str(brief_file.resolve())]
    shown = run.box_brief(text, files, "", run.write_targets(task), cwd=str(ledger))
    assert run.box_report(str(scan.resolve())) in shown and run.box_report(str(brief_file.resolve())) in shown


@pytest.mark.parametrize("kind", ["secret", "denied", "write_in_place", "oversized", "folder", "over_total"])
def test_a_no_git_path_a_box_must_not_copy_keeps_the_job_on_the_host(repo, monkeypatch, kind):
    repo_dir, run = repo
    from swarm.boxes import pins
    home = repo_dir.parent
    work = home / ".sessions" / "scan-b" / "work"; work.mkdir(parents=True)
    if kind == "secret":
        p = work / "notes.txt"; p.write_text('api_key = "|abcdef123456"\n'.replace("|", "")); body = f"Read {p}\n"
    elif kind == "denied":
        p = work / "denied.txt"; p.write_text("plain\n")
        monkeypatch.setattr(run.sandbox_ssh, "denied", lambda path: "denied" in str(path))
        body = f"Read {p}\n"
    elif kind == "write_in_place":
        p = work / "notes.txt"; p.write_text("plain\n"); body = f"Append to {p}\n"
    elif kind == "oversized":
        p = work / "big.txt"; p.write_text("x" * (pins.SHIP_MAX + 1)); body = f"Read {p}\n"
    elif kind == "folder":
        p = work / "sub"; p.mkdir(); body = f"Read {p}\n"
    else:
        monkeypatch.setattr(pins, "SHIP_JOB_MAX", 30)
        a = work / "a.txt"; b = work / "b.txt"; a.write_text("x" * 20); b.write_text("y" * 20); body = f"Read {a}\nRead {b}\n"
    task = {"id": "rfd-agentref-2", "cwd": str(work), "brief": body, "opts": {"output": str(work / "out" / "x.tsv")}}
    assert run.host_file_brief(task)
    r = run.host_only_reason(task["id"], task["opts"], str(work), body)
    assert r and r["kind"] in ("brief names host path", "writes a host path", "brief names a live file", "named files too big for a box"), r
    assert run.host_need(task["id"], str(work), body, task["opts"]) in ("names a host path", "brief names a live file", "writes a host path", "named files too big for a box")


def test_a_build_brief_ships_untracked_and_host_text_files_it_only_reads(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    live = repo_dir / "live.txt"; live.write_text("plain\n")
    outside = home.parent / "host-notes.txt"; outside.write_text("plain\n")
    tree = (str(repo_dir), str(repo_dir), None, None)
    far = f"Read {outside} and report.\n"   # outside home and outside the cwd: never copied, so the job stays here
    assert run.host_file_brief({"id": "fix-copy", "cwd": str(repo_dir), "brief": far}, tree)
    assert run.done_reports_named(far, cwd=str(repo_dir)) == []
    for body, p, tree in ((f"Read {live} and report.\n", live, (str(repo_dir), str(repo_dir), None, None)),
                          ("Read rel.txt and report.\n", repo_dir / "rel.txt", (str(repo_dir), str(repo_dir), None, None))):
        if p.name == "rel.txt": p.write_text("plain\n")
        task = {"id": "fix-copy", "cwd": str(repo_dir), "brief": body}
        assert not run.host_file_brief(task, tree), body
        assert run.host_only_reason(task["id"], {}, str(repo_dir), body) is None
        reports = run.done_reports_named(body, cwd=str(repo_dir))
        assert reports == [str(p.resolve())], reports
        shown = run.box_brief(body, reports, str(repo_dir), cwd=str(repo_dir))
        assert run.box_report(str(p.resolve())) in shown, shown
    write = repo_dir / "live.txt"
    body = f"Write the summary to {write}.\n"
    assert run.host_file_brief({"id": "fix-copy", "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None))
    assert run.host_only_reason("fix-copy", {}, str(repo_dir), body)["kind"] == "brief names host path"


def test_a_host_why_header_keeps_even_a_no_git_scan_on_the_host(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / ".sessions" / "scan-c" / "work"; work.mkdir(parents=True)
    a = work / "a.txt"; a.write_text("plain\n"); out = work / "out" / "x.tsv"
    body = f"host_why: needs the live database\nRead {a}\nWrite {out}\n"
    opts = {"host_why": "needs the live database", "output": str(out)}
    r = run.host_only_reason("rfd-agentref-3", opts, str(work), body)
    assert r and r["kind"] == "host_why" and "live database" in r["text"]
    assert run.host_need("rfd-agentref-3", str(work), body, opts) == "needs the live database"


def test_the_changed_host_pin_answers_over_sample_briefs(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / ".sessions" / "scan-d" / "work"; work.mkdir(parents=True)
    read = work / "a.txt"; read.write_text("plain\n"); out = work / "out" / "x.tsv"
    secret = work / "secret.txt"; secret.write_text("plain\n")
    big = work / "big.txt"; big.write_text("x" * 600_000)
    live = repo_dir / "notes.txt"; live.write_text("plain\n")
    outside = home.parent / "outside.txt"; outside.write_text("plain\n")
    old_new = [
        ("no-git scan read files + new output", f"Read {read}\nWrite {out}\n", str(work), "no git tree", ""),
        ("no-git secret file", f"Read {secret}\nWrite {out}\n", str(work), "no git tree", "brief names host path"),
        ("no-git oversized file", f"Read {big}\nWrite {out}\n", str(work), "no git tree", "brief names host path"),
        ("no-git write in place", f"Append to {read}\n", str(work), "no git tree", "brief names host path"),
        ("build untracked live read", f"Read {live} and report.\n", str(repo_dir), "brief names host path", ""),
        ("build host path read", f"Read {outside} and report.\n", str(repo_dir), "names a host path", "brief names host path"),
        ("build live write in place", f"Edit {live} in place.\n", str(repo_dir), "brief names a live file", "brief names host path"),
    ]
    for name, body, cwd, old, new in old_new:
        opts = {"output": str(out)} if cwd == str(work) else {}
        task = {"id": "rfd-agentref-4" if cwd == str(work) else "fix-table", "cwd": cwd, "brief": body, "opts": opts}
        r = run.host_only_reason(task["id"], opts, cwd, body)
        got = r["kind"] if r else ""
        assert got == new, f"{name}: old={old!r} new={got!r}"
        if old != new: assert run.host_need(task["id"], cwd, body, opts) in (new, "names a host path" if new.startswith("brief names host") else new)


def test_named_files_over_the_job_size_never_reach_a_box_in_part(repo, monkeypatch):
    repo_dir, run = repo
    from swarm.boxes import pins
    monkeypatch.setattr(pins, "SHIP_JOB_MAX", 30)
    a, b = repo_dir / "a.txt", repo_dir / "b.txt"; a.write_text("x" * 20); b.write_text("y" * 20)
    body = "Read a.txt and b.txt and report.\n"
    assert run.done_reports_named(body, cwd=str(repo_dir)) == [str(a.resolve()), str(b.resolve())], "the list is never silently emptied or cut"
    assert run.host_only_reason("fix-big", {}, str(repo_dir), body)["kind"] == "named files too big for a box"


def test_a_cwd_outside_home_may_send_its_own_files_but_no_secret_or_symlink_out(repo):
    repo_dir, run = repo
    far = repo_dir.parent.parent / "far"; far.mkdir()
    ok = far / "data.txt"; ok.write_text("plain\n")
    (far / "key.txt").write_text('api_key = "|abcdef123456"\n'.replace("|", ""))
    other = repo_dir.parent.parent / "other.txt"; other.write_text("plain\n")
    (far / "link").symlink_to(other.parent, target_is_directory=True)
    for name, ships in (("data.txt", True), ("key.txt", False), ("link/other.txt", False)):
        body = f"Read {far / name} and report.\n"
        assert bool(run.done_reports_named(body, cwd=str(far))) is ships, name
        assert run.host_file_brief({"id": "rfd-x", "cwd": str(far), "brief": body}) is not ships, name


def test_a_no_git_scan_under_local_state_ships_its_text_file_to_a_box(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / ".local" / "state" / "self-improve" / "scan" / "x.txt.d"; work.mkdir(parents=True)
    (work / "x.txt").write_text("plain text\n")
    body = "Read x.txt in this folder; write findings to x.txt.notes.md.\n"
    assert run.host_only_reason("scan-x", {}, str(work), body) is None, "the local state folder is not a secret"
    files = run.done_reports_named(body, cwd=str(work))
    assert [pathlib.Path(f).name for f in files] == ["x.txt"]
    separate = "Read x.txt in this folder.\nWrite findings to x.txt.notes.md.\n"
    assert run.host_only_reason("scan-x2", {}, str(work), separate) is None, "a longer filename on its own line is not this file"
    assert [pathlib.Path(f).name for f in run.done_reports_named(separate, cwd=str(work))] == ["x.txt"]
    cfg = home / ".config" / "scan"; cfg.mkdir(parents=True); (cfg / "a.txt").write_text("plain\n")
    assert run.host_only_reason("scan-cfg", {}, str(cfg), "Read a.txt and report.\n")["kind"] == "brief names a live file"


def test_a_denied_folder_and_a_parent_relative_file_keep_a_no_git_scan_here(repo, monkeypatch):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / "scan"; work.mkdir(); (work / "sub").mkdir(); (work / "a.txt").write_text("plain\n"); (home / "up.txt").write_text("plain\n")
    body = "Read a.txt and ../up.txt and report.\n"
    assert run.host_only_reason("rfd-y", {}, str(work), body)["text"] == "../up.txt"
    nested = "Read sub/../../up.txt and report.\n"
    assert run.host_only_reason("rfd-y", {}, str(work), nested)["text"] == "sub/../../up.txt"
    assert run.done_reports_named(nested, cwd=str(work)) == []
    dotted = "Read ./../up.txt and report.\n"
    assert run.host_only_reason("rfd-y", {}, str(work), dotted)["text"] == "./../up.txt"
    assert run.done_reports_named(dotted, cwd=str(work)) == []
    dotted_nested = "Read ./sub/../../up.txt and report.\n"
    assert run.host_only_reason("rfd-y", {}, str(work), dotted_nested)["text"] == "./sub/../../up.txt"
    assert run.done_reports_named(dotted_nested, cwd=str(work)) == []
    monkeypatch.setattr(run.sandbox_ssh, "denied", lambda path: str(path).endswith("scan"))
    assert run.host_only_reason("rfd-y", {}, str(work), "Read a.txt and report.\n")["kind"] == "repo denied on box"


def test_parent_relative_paths_in_a_flag_or_markdown_link_keep_a_no_git_scan_here(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / "scan"; work.mkdir(); (work / "sub").mkdir(); (work / "a.txt").write_text("plain\n"); (home / "up.txt").write_text("plain\n")
    for body, text in (("Run tool --file=../up.txt and report.\n", "../up.txt"),
                       ("Read [up.txt](../up.txt) and report.\n", "../up.txt"),
                       ("Read ../up.txt's contents and report.\n", "../up.txt"),
                       ("Read ./sub/../../up.txt/ and report.\n", "./sub/../../up.txt")):
        assert run.host_only_reason("rfd-z", {}, str(work), body)["text"] == text, body
        assert run.done_reports_named(body, cwd=str(work)) == [], body


def test_parent_relative_paths_with_spaces_or_punctuation_keep_a_no_git_scan_here(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / "scan"; work.mkdir()
    (home / "up file.txt").write_text("plain\n")
    (home / "up!.txt").write_text("plain\n")
    (home / "dir.").mkdir(); (home / "dir." / "up.txt").write_text("plain\n")
    for body, text in (('Read "../up file.txt" and report.\n', "../up file.txt"),
                       ("Read `../up file.txt` and report.\n", "../up file.txt"),
                       ("Read ../up!.txt and report.\n", "../up!.txt"),
                       ("Read ../dir./up.txt and report.\n", "../dir./up.txt"),
                       ("Read [up](./sub/../../up file.txt) and report.\n", "./sub/../../up file.txt")):
        assert run.host_only_reason("rfd-p", {}, str(work), body)["text"] == text, body
        assert run.done_reports_named(body, cwd=str(work)) == [], body


def test_parent_relative_paths_with_spaces_inside_sentences_or_link_titles_keep_a_no_git_scan_here(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / "scan"; work.mkdir()
    (home / "up file.txt").write_text("plain\n")
    (home / "up.txt").write_text("plain\n")
    (home / "it's.txt").write_text("plain\n")
    for body, text in (("Read ../up file.txt and report.\n", "../up file.txt"),
                       ('Read "see ../up file.txt" and report.\n', "../up file.txt"),
                       ('Read [up](../up file.txt "title") and report.\n', "../up file.txt"),
                       ("Read <../up file.txt> and report.\n", "../up file.txt"),
                       ("Read **../up file.txt** and report.\n", "../up file.txt"),
                       ("Read ../it's.txt and report.\n", "../it's.txt"),
                       ("Read ../up.txt#L1 and report.\n", "../up.txt"),
                       ("Read [up](../up.txt#L1) and report.\n", "../up.txt"),
                       ("Read ../up.txt:12 and report.\n", "../up.txt"),
                       ("Read ../up.txt?raw=1 and report.\n", "../up.txt")):
        assert run.host_only_reason("rfd-p", {}, str(work), body)["text"] == text, body
        assert run.done_reports_named(body, cwd=str(work)) == [], body


def test_every_reason_carries_the_matched_text_and_its_line(repo):
    repo_dir, run = repo
    work = repo_dir.parent / "scan3"; work.mkdir()
    for body, text in (("Fix f.\n\nRun it on this host.\n", "on this host"), ("Fix f.\ngit merge\nlane/x-1\nThen systemctl restart.\n", "systemctl"),
                       ("Fix f.\n\nhost_why: needs the GPU\n", "needs the GPU")):
        r = run.host_only_reason("fix-l", {}, str(work), body)
        want = next(n for n, l in enumerate(body.splitlines(), 1) if text in l)
        assert (r["text"], r["line"]) == (text, want), (body, r)
    assert run.host_file_brief({"id": "fix-l", "cwd": str(repo_dir), "brief": "Fix f.\n", "opts": {"host_why": "needs the GPU"}})


def test_offload_keeps_a_job_here_when_the_prompt_names_more_than_a_box_may_take(boxed, monkeypatch, tmp_path):
    r, tree = boxed
    from swarm.boxes import offload, pins
    monkeypatch.setattr(pins, "SHIP_JOB_MAX", 30)
    monkeypatch.setattr(offload, "sandbox_once", lambda *a, **k: pytest.fail("a box run without some inputs"))
    for n in ("a.txt", "b.txt"): (pathlib.Path(tree[0]) / f"u-{n}").write_text("x" * 20)
    task = {"id": "fix-9", "cwd": tree[0], "brief": "Fix the parser bug.\n", "opts": {}}
    assert r.offload("free", task, tree, "Read u-a.txt and u-b.txt.\n", 60) is None
    assert task["host_reason"] == "box fallback" and offload.BOX_FAILS["fix-9"] == 2


def test_offload_host_reason_keeps_a_boxless_lane_reason_and_names_a_land_job(boxed):
    from swarm.boxes import offload
    task = {"id": "landhost-x-20270102", "cwd": "/tmp", "brief": "Land it.\n", "opts": {"where": "host"}}
    offload._offload_host_reason(task, "lane cannot run on box: devin CLI stays on this host")
    assert task["host_reason"] == "lane cannot run on box: devin CLI stays on this host"   # never masked by the pin
    task2 = {"id": "landhost-x-20270102", "cwd": "/tmp", "brief": "Land it.\n", "opts": {"where": "host"}}
    offload._offload_host_reason(task2, "pinned where:host")
    assert task2["host_reason"] == "lane cannot run on box: land job merges the host checkout"
    task3 = {"id": "build-x", "cwd": "/tmp", "brief": "Build it.\n", "opts": {"where": "host"}}
    offload._offload_host_reason(task3, "pinned where:host")
    assert task3["host_reason"] == "pinned where:host"


def test_host_tool_words_pin_a_folder_scan_but_not_a_repo_brief(repo):
    repo_dir, run = repo
    work = repo_dir.parent / "scan2"; work.mkdir(); (work / "a.txt").write_text("plain\n")
    body = "Read a.txt.\nThen curl 127.0.0.1.\n"
    r = run.host_only_reason("rfd-z", {}, str(work), body)
    assert (r["kind"], r["text"], r["line"]) == ("uses 127.0.0.1", "127.0.0.1", 2)
    assert run.host_only_reason("fix-z", {}, str(repo_dir), "Bind the server to 127.0.0.1.\n") is None
    assert run.host_only_reason("fix-z", {}, str(repo_dir), "The code example passes /tmp to it.\n") is None


def test_a_dotless_or_glob_name_is_shipped_when_read_and_pinned_when_a_glob(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / ".sessions" / "scan-mk" / "work"; work.mkdir(parents=True)
    mk = work / "Makefile"; mk.write_text("all:\n")
    out = work / "out" / "x.tsv"
    body = f"Read Makefile and report.\nWrite {out}\n"
    assert run.host_only_reason("rfd-mk1", {"output": str(out)}, str(work), body) is None
    assert run.done_reports_named(body, cwd=str(work)) == [str(mk.resolve())]
    (repo_dir / "Makefile").write_text("all:\n")
    body2 = "Read Makefile and report.\n"
    assert run.host_only_reason("fix-mk1", {}, str(repo_dir), body2) is None
    assert run.done_reports_named(body2, cwd=str(repo_dir)) == [str((repo_dir / "Makefile").resolve())]
    (work / "a.txt").write_text("a\n"); (work / "b.txt").write_text("b\n")
    gbody = f"Read *.txt and report.\nWrite {out}\n"
    r = run.host_only_reason("rfd-gl1", {"output": str(out)}, str(work), gbody)
    assert r and r["kind"] == "brief names a live file" and r["text"] == "*.txt"
    assert run.done_reports_named(gbody, cwd=str(work)) == []
    assert run.write_targets({"id": "rfd-gl1", "cwd": str(work), "brief": gbody, "opts": {"output": str(out)}}) == {str(out.resolve()): str(out.resolve().relative_to(home.resolve()))}


def test_binary_bytes_and_symlink_directories_are_never_shipped(repo):
    repo_dir, run = repo
    home = repo_dir.parent
    work = home / ".sessions" / "scan-bin2" / "work"; work.mkdir(parents=True)
    b = work / "bin.txt"; b.write_bytes(b"abc\x00def")
    assert not run.box_ships_file(b)
    assert run.host_only_reason("rfd-bin1", {}, str(work), f"Read {b} and report.\n")["kind"] == "brief names host path"
    real = work / "real"; real.mkdir(); (real / "data.txt").write_text("plain\n")
    (work / "linkdir").symlink_to(real, target_is_directory=True)
    lbody = "Read linkdir/data.txt and report.\n"
    assert run.host_only_reason("rfd-ln1", {}, str(work), lbody)["kind"] == "brief names a live file"
    assert run.done_reports_named(lbody, cwd=str(work)) == []


def test_a_failed_or_reattached_scan_cleans_its_scratch_repo_and_keeps_output(boxed, monkeypatch):
    import io, tarfile, tempfile
    from swarm.boxes import offload, pins
    run, tree = boxed
    repo_dir = pathlib.Path(tree[0]); home = repo_dir.parent; monkeypatch.setenv("HOME", str(home))
    work = home / ".sessions" / "scan-cl" / "work"; (work / "out").mkdir(parents=True)
    a = work / "a.txt"; a.write_text("a\n"); out = work / "out" / "x.tsv"
    brief = f"Read {a}\nWrite {out}\n"
    task = {"id": "rfd-agentref-cl1", "cwd": str(work), "brief": brief, "opts": {"output": str(out)}}
    monkeypatch.setattr(offload, "sandbox_once", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert run.offload("free", task, None, brief, 60) is None
    assert "_job_tmp" not in task and not task.get("ssh_only")
    # reattach of a recorded scratch scan rebuilds the tree and lands its named output
    att = {"model": "m", "variant": None, "t0": time.time(), "dead": False, "scratch": True}
    task2 = {"id": "rfd-agentref-cl2", "cwd": str(work), "brief": brief, "opts": {"output": str(out)}, "_attach": att}
    def fake_once(lane, t, tr, log, fresh, **kw):
        assert git(tr[1], "rev-parse", "--is-inside-work-tree") == "true"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            rel = t["box_writes"][str(out.resolve())]; data = b"row\t2\n"
            info = tarfile.TarInfo(rel); info.size = len(data); tf.addfile(info, io.BytesIO(data))
        raw = buf.getvalue(); offload.land_writes(lane, t, raw, t["box_writes"]); return "ok", "kept", raw
    monkeypatch.setattr(run, "sandbox_once", fake_once); monkeypatch.setattr(offload, "sandbox_once", fake_once)
    monkeypatch.setattr(run._offload, "sandbox_once", fake_once); monkeypatch.setattr(offload, "sandbox_once", fake_once)
    got = run.offload("free", task2, None, brief, 60)
    assert got and got[0] == "ok"
    assert out.read_text() == "row\t2\n" and "_job_tmp" not in task2


def test_tracked_globs_and_folder_words_leave_a_repo_brief_free(repo):
    repo_dir, run = repo
    (repo_dir / "pkg").mkdir(); (repo_dir / "work").mkdir(); (repo_dir / "work" / "live.log").write_text("x\n")
    for n in ("a.py", "b.py"): (repo_dir / "pkg" / n).write_text("x = 1\n")
    git(repo_dir, "add", "pkg"); git(repo_dir, "commit", "-qm", "pkg")
    why = lambda body: run.host_only_reason("fix-gl9", {}, str(repo_dir), body)
    assert why("Fix the lint in pkg/*.py and **/a.py.\n") is None
    assert why("The work is small.\n") is None, "a word that is also a folder name is prose"
    assert why("Read work/*.log and report.\n")["kind"] == "brief names a live file"
    (repo_dir / "pkg" / "c.py").write_text("x = 1\n")
    assert why("Fix the lint in pkg/*.py again.\n")["kind"] == "brief names a live file"


def test_a_where_host_pin_the_claim_drops_is_not_reported_host_only(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=2)})
    r = st.load("run")
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_a37, "key", lambda: "k")
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda p: True)
    repo = mkrepo(tmp_path / "repo")
    body = "Fix a.txt and commit.\n"
    assert r.host_need("fix-nopin", str(repo), body, {"where": "host"}, "free") == ""
    assert not r.host_only("fix-nopin", {"where": "host"}, str(repo), body, "free"), "add and the claim agree: a pin host_need cannot name is not host only"
    assert r.host_need("fix-why", str(repo), body, {"where": "host", "host_why": "needs gpu"}, "free") == "needs gpu"
    assert r.host_only("fix-why", {"where": "host", "host_why": "needs gpu"}, str(repo), body, "free"), "a pin with a host_why stays host only"


def test_add_warns_that_a_where_host_pin_without_host_why_will_be_ignored(monkeypatch, tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    class R: host_need = staticmethod(lambda *a, **k: "")
    monkeypatch.setattr(cli, "runner", lambda: R)
    assert "ignored at claim" in cli.where_host_warning("fix-x", {"cwd": str(repo), "where": "host"}, "Fix f.")
    assert cli.where_host_warning("fix-x", {"cwd": str(repo), "where": "host", "host_why": "needs gpu"}, "Fix f.") == ""


def test_a_where_sandbox_brief_is_not_host_only_and_add_names_the_way_out_for_a_live_file(swarm_stack, tmp_path, monkeypatch):
    import types
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=2)})
    r = st.load("run")
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    repo = mkrepo(tmp_path / "repo")
    (repo / "STATUS.tsv").write_text("x\n")
    body = "Update the tally from STATUS.tsv.\n"
    assert r.host_only_reason("fix-live", {}, str(repo), body)["kind"] == "brief names a live file"
    opts = {"where": "sandbox", "run": "true"}
    assert r.host_only_reason("fix-live", opts, str(repo), body) is None, "an explicit sandbox ask runs on a box even when a live file is named"
    monkeypatch.setattr(cli, "runner", lambda: types.SimpleNamespace(host_only_reason=r.host_only_reason))
    line = cli.host_only_line("fix-live", {"cwd": str(repo)}, body)
    assert "brief names a live file" in line and "where: sandbox" in line, line


def test_a_self_contained_no_git_ask_runs_on_a_box_and_brings_its_report_back(boxed, monkeypatch, tmp_path):
    import pathlib
    from swarm.boxes import offload
    run, _tree = boxed
    home = tmp_path / "ask-home"; home.mkdir(); monkeypatch.setenv("HOME", str(home))
    d = home / ".cache" / "swarm-ask" / "ask-20261229150211"; d.mkdir(parents=True)
    brief = "How should geometry choice sit? Answer in a short report.\n"
    task = {"id": "ask-20261229150211", "cwd": str(d), "brief": brief, "opts": {}, "t_start": 0}
    assert run.host_only_reason(task["id"], task["opts"], str(d), brief) is None
    assert run.host_file_brief(task) is False
    seen = {}

    def fake_once(lane, t, tree, log, fresh, **kw):
        seen["tree"] = tree
        assert git(tree[1], "ls-files") == ""
        (pathlib.Path(tree[1]) / "report.md").write_text("answer\n")
        git(tree[1], "add", "report.md"); git(tree[1], "commit", "-q", "-m", "report")
        return "ok", "commits=1", "log"
    monkeypatch.setattr(offload, "sandbox_once", fake_once)
    got = run.offload("free", task, None, brief, 60)
    assert got and got[0] == "ok", task.get("host_reason")
    assert seen["tree"][1] != str(d)
    assert (d / "report.md").read_text() == "answer\n"

def test_a_temp_dir_output_of_a_no_git_folder_job_stays_on_the_host(repo, tmp_path):
    repo_dir, run = repo
    work = tmp_path / "nogit"; work.mkdir()
    (work / "data.csv").write_text("a,b\n1,2\n")
    body = "Summarize data.csv and write the report to /tmp/swarm-ask-x/out.md.\n"
    r = run.host_only_reason("ask-tmpout", {}, str(work), body)
    assert r and r["kind"] == "writes a host path", r
    body_ro = "Summarize data.csv; /tmp/swarm-ask-x/out.md is read-only input.\n"
    assert run.host_only_reason("ask-tmpout-ro", {}, str(work), body_ro) is None, "a temp path nobody writes does not pin"


def test_a_file_passed_after_equals_reaches_the_box(repo, tmp_path):
    repo_dir, run = repo
    work = tmp_path / "nogit2"; work.mkdir()
    (work / "data.csv").write_text("a,b\n1,2\n")
    body = "Run --input=data.csv and report.\n"
    assert run.host_only_reason("ask-eq", {}, str(work), body) is None, "only-reads file after = is box-safe"
    files = run.done_reports_named(body, cwd=str(work))
    assert files and pathlib.Path(files[0]).name == "data.csv", files
    shown = run.box_brief(body, files, cwd=str(work))
    assert "--input=/tmp/swarm-reports" in shown and shown.split("--input=")[1].split()[0].endswith("data.csv"), shown
    (work / "key.txt").write_text('api_key = "|abcdef123456"\n'.replace("|", ""))
    r = run.host_only_reason("ask-eq-secret", {}, str(work), "Run --input=key.txt and report.\n")
    assert r and r["kind"] == "brief names a live file", r

def test_a_tracked_relative_folder_named_in_paths_is_box_eligible(repo):
    repo_dir, run = repo
    (repo_dir / "spawn").mkdir(); (repo_dir / "spawn" / "a.py").write_text("x = 1\n")
    git(repo_dir, "add", "spawn/a.py"); git(repo_dir, "commit", "-qm", "spawn")
    for body in ("paths: spawn/\nWork on the job.\n", "Work in spawn/ now.\n"):
        task = {"id": "fix-1", "cwd": str(repo_dir), "brief": body}
        assert run.host_only_reason("fix-1", {}, str(repo_dir), body) is None, body
        assert run.host_file_brief(task) is False, body


def test_a_produced_relative_folder_named_in_output_is_box_eligible(repo):
    repo_dir, run = repo
    (repo_dir / "spawn").mkdir(); (repo_dir / "spawn" / "out.txt").write_text("old\n")
    body = "output: spawn/\nWrite the summary there.\n"
    task = {"id": "fix-1", "cwd": str(repo_dir), "brief": body}
    assert run.host_only_reason("fix-1", {}, str(repo_dir), body) is None
    assert run.host_file_brief(task) is False


def test_a_produced_relative_file_named_in_output_is_box_eligible(repo):
    repo_dir, run = repo
    (repo_dir / "out.txt").write_text("old\n")
    body = "output: out.txt\nWrite the summary into out.txt.\n"
    task = {"id": "fix-1", "cwd": str(repo_dir), "brief": body}
    assert run.host_only_reason("fix-1", {}, str(repo_dir), body) is None
    assert run.host_file_brief(task) is False


def test_a_live_untracked_file_named_only_in_paths_keeps_the_host_pin(repo):
    repo_dir, run = repo
    (repo_dir / "out.txt").write_text("live\n")
    body = "paths: out.txt\nWrite the summary into out.txt.\n"
    task = {"id": "fix-1", "cwd": str(repo_dir), "brief": body}
    r = run.host_only_reason("fix-1", {}, str(repo_dir), body)
    assert r and r["kind"] == "brief names a live file", r
    assert run.host_file_brief(task)


def test_a_cwd_root_output_does_not_void_the_live_file_pin(repo):
    repo_dir, run = repo
    (repo_dir / "live.txt").write_text("live\n")
    for root in (".", "./"):
        body = f"output: {root}\nEdit live.txt and report.\n"
        task = {"id": "fix-1", "cwd": str(repo_dir), "brief": body}
        r = run.host_only_reason("fix-1", {}, str(repo_dir), body)
        assert r and r["kind"] == "brief names a live file", (root, r)
        assert run.host_file_brief(task), root


def test_a_denied_produced_file_keeps_the_host_pin(repo, monkeypatch):
    repo_dir, run = repo
    p = repo_dir / "denied.txt"; p.write_text("plain\n")
    monkeypatch.setattr(run.sandbox_ssh, "denied", lambda path: str(path).endswith("denied.txt"))
    body = "output: denied.txt\nWrite there.\n"
    task = {"id": "fix-1", "cwd": str(repo_dir), "brief": body}
    r = run.host_only_reason("fix-1", {}, str(repo_dir), body)
    assert r and r["kind"] == "brief names a live file", r
    assert run.host_file_brief(task)


def test_an_untracked_live_folder_not_produced_by_the_job_keeps_the_host_pin(repo):
    repo_dir, run = repo
    (repo_dir / "held").mkdir(); (repo_dir / "held" / "x.md").write_text("live\n")
    body = "Read the briefs in held/.\n"
    task = {"id": "fix-1", "cwd": str(repo_dir), "brief": body}
    r = run.host_only_reason("fix-1", {}, str(repo_dir), body)
    assert r and r["kind"] == "brief names a live file", r
    assert run.host_file_brief(task)

# merged from test_pin_family_1226.py
"""Model-family pins survive relaning; merged briefs inherit their parts' pin and family."""
import os as _pinfamily1226_os
import pathlib as _pinfamily1226_pathlib
import time as _pinfamily1226_time

from conftest import lane as _pinfamily1226_lane, mkrepo as _pinfamily1226_mkrepo, point_root as _pinfamily1226_point_root
from swarm.core import pools


def _lanes():
    return {"ds": {"model": "prov/deepseek-x", "models": ["prov/exact-deepseek"]},
            "other": {"model": "prov/intellect-y"}}


def test_model_family_gate_matches_family_exact_ids_and_no_pin():
    from swarm.core import claim
    saved = pools.R.get("lanes")
    pools.R["lanes"] = _lanes()
    try:
        assert claim._model_family_ok("ds", "") is True
        assert claim._model_family_ok("ds", "deepseek") is True          # family name inside the lane model
        assert claim._model_family_ok("ds", "exact-deepseek") is True    # exact id from the lane models list
        assert claim._model_family_ok("other", "deepseek") is False      # wrong family
        assert claim._model_family_ok("other", "") is True
    finally:
        pools.R["lanes"] = saved or {}


def test_merged_text_inherits_the_parts_model_family_and_strictest_pin():
    from swarm.core.landing import batch
    items = []
    for tid in ("sw-a", "sw-b"):
        p = _pinfamily1226_pathlib.Path(f"/q/{tid}.md")
        items.append((p, f"cwd: /r\nlane: any\nmodel: deepseek\nby: a\nFix {tid}.\n",
                      {"lane": "any", "model": "deepseek", "by": "a"}, f"Fix {tid}.\n"))
    text = batch._merged_text("/r", items, None)
    assert "lane: any\n" in text and "model: deepseek\n" in text
    assert ". sw-a" in text and ". sw-b" in text


def test_merged_text_keeps_conflicting_families_apart_and_a_pinned_lane_strictest():
    from swarm.core.landing import batch
    items = [(_pinfamily1226_pathlib.Path("/q/sw-a.md"), "t", {"lane": "any", "model": "deepseek"}, "Fix a.\n"),
             (_pinfamily1226_pathlib.Path("/q/sw-b.md"), "t", {"lane": "ds", "model": "claude"}, "Fix b.\n")]
    text = batch._merged_text("/r", items, None)
    assert text.splitlines()[1] == "lane: ds"
    assert "model:" not in text[:120]
    assert ". sw-a" in text and ". sw-b" in text


def test_review_fixes_inherit_the_build_brief_pin_and_model_family(tmp_path):
    import datetime as dt
    import types
    from swarm.addons import operator
    from swarm.core.landing import ready
    for d in ("out", "done", "queue", "taken", "queue-merged", "queue-parked"):
        (tmp_path / d).mkdir()
    (tmp_path / "out" / "rv-a-1.fw.log").write_text("Review of the branch:\nFix it.\nVERDICT: fix first\n")
    dt.datetime.now(dt.timezone.utc).timestamp()
    (tmp_path / "done" / "rv-a-1.md").write_text("cwd: /tmp\nlane: ds\nmodel: deepseek\nReview the branch.\n")
    added = []
    git = lambda repo, *a: ".git" if "--git-common-dir" in a else ("abc" if "--verify" in a else "")
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, FIX_DAYS=7, FIX_PER_RUN=5,
        land_ready=types.SimpleNamespace(review_outcome=ready.review_outcome, wants_fix=ready.wants_fix,
                                         dropped_branches=lambda root: set(), listing=ready.listing,
                                         starting=ready.starting, base_of=lambda repo: "main", git=git),
        landed_branch=lambda repo, branch: False,
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        swarm=lambda *a: (0, ""),
    )
    operator.review_fixes({}, env=env)
    assert added and added[0][0] == "fx-a-1"
    text = added[0][1]
    assert "\nlane: ds\n" in text and "\nmodel: deepseek\n" in text, text


def test_groom_small_keeps_different_model_families_apart(swarm_stack, tmp_path, monkeypatch):
    import os
    import time
    from conftest import lane, mkrepo
    monkeypatch.setenv("SWARM_COPY_ACTS", "1")
    st = swarm_stack({"plain": _pinfamily1226_lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import groom
    (st.root / "queue-merged").mkdir()
    repo = _pinfamily1226_mkrepo(tmp_path / "repo")

    def brief(tid, model):
        p = st.root / "queue" / f"{tid}.md"
        p.write_text(f"cwd: {repo}\nlane: any\nby: alice\nmodel: {model}\nFix {tid}; REPORT: result.\n")
        _pinfamily1226_os.utime(p, (_pinfamily1226_time.time() - 120,) * 2)

    brief("sw-a", "deepseek")
    brief("sw-b", "deepseek")
    brief("sw-c", "claude")
    groom.groom(st.root, False, {})
    got = sorted(p.stem for p in (st.root / "queue").glob("*.md"))
    carriers = [t for t in got if t.startswith("merged-sw-")]
    assert len(carriers) == 1 and "sw-c" in got and "sw-a" not in got and "sw-b" not in got, got
    text = (st.root / "queue" / f"{carriers[0]}.md").read_text()
    assert "model: deepseek\n" in text and ". sw-a" in text and ". sw-b" in text and "sw-c" not in text

def _put(queue, name, cwd, body, extra=""):
    f = queue / f"{name}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{extra}{body}\n")
    _pinfamily1226_os.utime(f, (_pinfamily1226_time.time() - 60,) * 2)
    return f


def test_a_private_repo_drops_a_second_review_pin_whose_family_is_public_only(swarm_stack, tmp_path):
    stack = swarm_stack({
        "subq": _pinfamily1226_lane(model="test/subq", privacy="public", cap=1),
        "other": _pinfamily1226_lane(model="test/other", privacy="any", cap=1),
    })
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    _pinfamily1226_point_root(root, run)
    repo = _pinfamily1226_mkrepo(tmp_path / "unlisted-repo")   # unlisted: private
    f = _put(root / "queue", "rv2-supply-unlisted-repo", repo,
             "Second review.\n", extra="model: subq\npri: 7\n")
    assert run.take("subq") is None, "public-only lane must refuse the private repo review"
    text = f.read_text()
    assert "model:" not in text[:120], f"the unusable pin must be dropped, got: {text[:120]!r}"
    task = run.take("other")
    assert task and task["id"] == "rv2-supply-unlisted-repo", "the unpinned review is claimable by any lane"


def test_a_public_repo_keeps_the_pin_and_only_its_family_takes_it(swarm_stack, tmp_path):
    repos = {"workspace": str(tmp_path / "workspace"), "public": [str(tmp_path / "pub")],
             "safe": [], "private": [], "shared_dirs": []}
    stack = swarm_stack({
        "subq": _pinfamily1226_lane(model="test/subq", privacy="public", cap=1),
        "other": _pinfamily1226_lane(model="test/other", privacy="any", cap=1),
    }, repos=repos)
    root = stack.root
    from swarm.app import runner as _runner
    run = _runner()
    _pinfamily1226_point_root(root, run)
    repo = _pinfamily1226_mkrepo(tmp_path / "pub")
    f = _put(root / "queue", "rv2-supply-pub", repo,
             "Second review.\n", extra="model: subq\npri: 7\n")
    assert f.exists()
    assert "model: subq" in f.read_text(), "a public repo keeps the pin"
    assert run.take("other") is None, "another family must not take the pinned review"
    task = run.take("subq")
    assert task and task["id"] == "rv2-supply-pub", "the family lane takes it"

# merged from test_ignored_lane_pins_1229.py
"""brief.ignored_lane_pins: a pin to a listed lane runs as lane: any, never waiting for that lane."""
import os as _ignoredlanepins1229_os
import time as _ignoredlanepins1229_time

from conftest import lane as _ignoredlanepins1229_lane, mkrepo as _ignoredlanepins1229_mkrepo
from swarm.core import settings

CFG = {"brief": {"ignored_lane_pins": ["devin", "devinhaiku", "devinsonnet"]}}


def test_effective_lane_and_unpinned_text_follow_the_config_key():
    assert settings.effective_lane("devinsonnet", CFG) == "any"
    assert settings.effective_lane("other", CFG) == "other"
    assert settings.effective_lane("devin", {"brief": {"ignored_lane_pins": []}}) == "devin"
    text = "cwd: /r\nlane: devinhaiku\nBrowse the page and report.\n"
    assert settings.unpinned_text(text, CFG) == "cwd: /r\nlane: any\nBrowse the page and report.\n"
    assert settings.unpinned_text(text, {}) == text


def test_an_ignored_pin_is_taken_by_a_non_devin_lane_at_once(swarm_stack, tmp_path, monkeypatch):
    lanes = {"devin": _ignoredlanepins1229_lane(tool="devin", model="swe-2-1-max", gateway="d", cap=1, keep_pins="wait"),
             "other": _ignoredlanepins1229_lane(model="f/m", gateway="g", cap=1)}
    st = swarm_stack(lanes, brief=CFG["brief"])
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    repo = _ignoredlanepins1229_mkrepo(tmp_path / "repo")
    body = "Browse the page in a browser and commit the fix.\n"
    assert r.kept_pin("devin", "other") is False, "keep_pins on an ignored lane holds nothing"
    assert r.lane_refuses_brief("other", "browser-job", "devin", str(repo), body, {}, False, 1, 60) == ""
    f = st.root / "queue" / "browser-job.md"
    f.write_text(f"cwd: {repo}\nlane: devin\n{body}")
    _ignoredlanepins1229_os.utime(f, (_ignoredlanepins1229_time.time() - 60,) * 2)   # one minute old: the old 10-minute relane cannot be what takes it
    t = r.take("other")
    assert t and t["id"] == "browser-job", "a non-Devin lane takes the Devin-pinned brief without waiting"
    assert "lane: any" in (st.root / "taken" / "browser-job.md").read_text()


def test_queue_brief_never_writes_an_ignored_lane(swarm_stack, tmp_path, monkeypatch):
    lanes = {"devin": _ignoredlanepins1229_lane(tool="devin", model="swe-2-1-max", gateway="d", cap=1),
             "other": _ignoredlanepins1229_lane(model="f/m", gateway="g", cap=1)}
    st = swarm_stack(lanes, brief=CFG["brief"])
    r = st.load("run")
    repo = _ignoredlanepins1229_mkrepo(tmp_path / "repo")
    f = st.root / "queue" / "retry-job.md"
    assert r.queue_brief(f, f"cwd: {repo}\nlane: devinhaiku\nBrowse the page and commit.\n", hold_running=False)
    text = f.read_text()
    assert "lane: any" in text and "devinhaiku" not in text


def test_hamster_review_uses_any_when_its_lane_is_ignored(tmp_path, monkeypatch):
    from swarm.addons import feedback
    from swarm.core.landing import proof

    root, ws = tmp_path / "state", tmp_path / "workspace"
    repo = ws / "pubrepo"
    repo.mkdir(parents=True)
    (root / "done").mkdir(parents=True)
    (root / "done" / "job.md").write_text(f"cwd: {repo}\nlane: any\nBuild the source change and run its narrow test.\n")
    proof.landed_file(root).write_text("lane/job-swarm\n")
    cfg = {"brief": {"ignored_lane_pins": ["hamster"]}, "repos": {"workspace": str(ws), "public": ["pubrepo"], "safe": [], "private": []}}
    monkeypatch.setattr(feedback.config, "load", lambda: cfg)
    sha = "a" * 40

    def fake_git(cwd, *args):
        if args[:1] == ("rev-parse",): return sha + "\n"
        if args[:1] == ("rev-list",): return f"{sha} {'b' * 40}\n"
        if args[:1] == ("diff",): return "diff --git a/x b/x\n+answer\n"
        if args[:1] == ("log",): return "small change\n"
        return ""

    monkeypatch.setattr(feedback, "git", fake_git)
    picks = list(feedback.hamster_reviews(set(), root, "hamster"))
    assert len(picks) == 1
    _key, _stem, text = picks[0]
    assert "\nlane: any\n" in text and "\nlane: hamster\n" not in text

# merged from test_subq_pin_box_1229.py
"""A brief pinned to lane subq (keep_pins always) must run on subq, not on another lane, box or host."""
import os as _subqpinbox1229_os
import time as _subqpinbox1229_time

from conftest import commit, git as _subqpinbox1229_git, lane as _subqpinbox1229_lane, mkrepo as _subqpinbox1229_mkrepo


def _stack(swarm_stack, tmp_path):
    repos = {"workspace": str(tmp_path / "workspace"), "public": [str(tmp_path / "pub")],
             "safe": [], "private": [], "shared_dirs": []}
    st = swarm_stack({
        "subq": _subqpinbox1229_lane(tool="subq", model=None, gateway="subq", privacy="public", cap=1, only="rv", keep_pins="always"),
        "prime": _subqpinbox1229_lane(model="test/prime", gateway="prime", cap=1),
    }, repos=repos)
    r = st.load("run")
    return st, r


def test_pinned_subq_rv_sandbox_brief_stays_on_subq(swarm_stack, monkeypatch, tmp_path):
    st, r = _stack(swarm_stack, tmp_path)
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r.claim, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "devin_ok", lambda _subqpinbox1229_lane=None: True)
    monkeypatch.setattr(r._offload, "devin_ok", lambda _subqpinbox1229_lane=None: True)
    monkeypatch.setattr(r, "box_available", lambda: True)
    monkeypatch.setattr(r._offload, "box_available", lambda: True)
    repo = _subqpinbox1229_mkrepo(tmp_path / "pub")
    base = _subqpinbox1229_git(repo, "rev-parse", "HEAD").strip()
    sha = commit(repo, "change", _subqpinbox1229_time.time())
    f = st.root / "queue" / "rv-subq-delegate-1229.md"
    f.write_text(f"cwd: {repo}\nlane: subq\nwhere: sandbox\nrun: boxrun . true\ncommits {base[:12]}..HEAD\nReview the branch.\n")
    _subqpinbox1229_os.utime(f, (_subqpinbox1229_time.time() - 60,) * 2)
    assert r.take("prime") is None, "keep_pins always: another lane must not take the pinned sandbox review"
    import swarm.core.claim as _c
    task = r.take("subq")
    assert task and task["id"] == "rv-subq-delegate-1229", "the pinned lane takes it (host when the box cannot)"


def test_pinned_subq_sandbox_brief_runs_on_host_when_box_cannot_take_it(swarm_stack, monkeypatch, tmp_path):
    st, r = _stack(swarm_stack, tmp_path)
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r.claim, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "box_available", lambda: False)
    monkeypatch.setattr(r._offload, "box_available", lambda: False)
    monkeypatch.setattr(r, "sandbox_once", lambda *a, **k: (_ for _ in ()).throw(AssertionError("box must not run a blocked lane")))
    monkeypatch.setattr(r._offload, "sandbox_once", lambda *a, **k: (_ for _ in ()).throw(AssertionError("box must not run a blocked lane")))
    repo = _subqpinbox1229_mkrepo(tmp_path / "pub")
    base = _subqpinbox1229_git(repo, "rev-parse", "HEAD").strip()
    commit(repo, "change", _subqpinbox1229_time.time())
    tree = (str(repo), str(repo), "main", base)
    f = st.root / "queue" / "rv-subq-sample-repo-1229.md"
    f.write_text(f"cwd: {repo}\nlane: subq\nwhere: sandbox\nrun: boxrun . true\ncommits {base[:12]}..HEAD\nReview the branch.\n")
    _subqpinbox1229_os.utime(f, (_subqpinbox1229_time.time() - 60,) * 2)
    assert r.take("prime") is None, "keep_pins always: another lane must not take the pinned sandbox review"
    task = r.take("subq")
    assert task and task["id"] == "rv-subq-sample-repo-1229", "the pinned lane takes it"
    assert "no box support" in r.box_block_reason("subq")
    assert r.sandbox_run("subq", task, tree, str(repo)) is None, "a lane that cannot use a box runs the pinned brief on host"


def test_pinned_subq_rv_host_brief_stays_on_subq(swarm_stack, monkeypatch, tmp_path):
    st, r = _stack(swarm_stack, tmp_path)
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r.claim, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "devin_ok", lambda _subqpinbox1229_lane=None: True)
    monkeypatch.setattr(r._offload, "devin_ok", lambda _subqpinbox1229_lane=None: True)
    repo = _subqpinbox1229_mkrepo(tmp_path / "pub")
    base = _subqpinbox1229_git(repo, "rev-parse", "HEAD").strip()
    sha = commit(repo, "change", _subqpinbox1229_time.time())
    f = st.root / "queue" / "rv-rows-verify-subq-1229.md"
    f.write_text(f"cwd: {repo}\nlane: subq\ncommits {base[:12]}..HEAD\nReview the rows.\n")
    _subqpinbox1229_os.utime(f, (_subqpinbox1229_time.time() - 60,) * 2)
    assert r.take("prime") is None, "keep_pins always: another lane must not take the pinned review"
    task = r.take("subq")
    assert task and task["id"] == "rv-rows-verify-subq-1229", "the pinned lane takes it"


def test_pinned_subq_review_stays_off_another_subq_lane(swarm_stack, monkeypatch, tmp_path):
    repos = {"workspace": str(tmp_path / "workspace"), "public": [str(tmp_path / "pub")],
             "safe": [], "private": [], "shared_dirs": []}
    st = swarm_stack({
        "subq": _subqpinbox1229_lane(tool="subq", model="test/subq", gateway="subq", privacy="public", cap=1, only="rv", keep_pins="always"),
        "subq2": _subqpinbox1229_lane(tool="subq", model="test/subq2", gateway="subq2", privacy="public", cap=1, only="rv"),
    }, repos=repos)
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r._offload, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r.claim, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "devin_ok", lambda _subqpinbox1229_lane=None: True)
    monkeypatch.setattr(r._offload, "devin_ok", lambda _subqpinbox1229_lane=None: True)
    repo = _subqpinbox1229_mkrepo(tmp_path / "pub")
    base = _subqpinbox1229_git(repo, "rev-parse", "HEAD").strip()
    commit(repo, "change", _subqpinbox1229_time.time())
    f = st.root / "queue" / "rv-subq-delegate-1229.md"
    f.write_text(f"cwd: {repo}\nlane: subq\ncommits {base[:12]}..HEAD\nReview the branch.\n")
    _subqpinbox1229_os.utime(f, (_subqpinbox1229_time.time() - 60,) * 2)
    assert r.take("subq2") is None, "keep_pins always: another subq lane must not take the pinned review"
    task = r.take("subq")
    assert task and task["id"] == "rv-subq-delegate-1229", "the pinned lane takes it"

# merged from test_hostpins_fp_1231.py
"""FX-973 hostpin false positives: mention-only paths and words, a repo the mirror holds branch-for-branch, and read-only scans."""
import pathlib as _hostpinsfp1231_pathlib, subprocess as _hostpinsfp1231_subprocess, sys as _hostpinsfp1231_sys

import pytest as _hostpinsfp1231_pytest

from swarm.boxes import mirror, pins


def _hostpinsfp1231_git(_hostpinsfp1231_repo, *a):
    return _hostpinsfp1231_subprocess.run(["git", "-C", str(_hostpinsfp1231_repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True, check=True).stdout.strip()


@_hostpinsfp1231_pytest.fixture
def _hostpinsfp1231_repo(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"; r_dir = home / "repo"; r_dir.mkdir(parents=True); monkeypatch.setenv("HOME", str(home))
    st = swarm_stack({})
    run_mod = st.load("run")
    pins.configure(run_mod)
    _hostpinsfp1231_git(r_dir, "init", "-q", "-b", "main"); (r_dir / "f").write_text("x"); _hostpinsfp1231_git(r_dir, "add", "f"); _hostpinsfp1231_git(r_dir, "commit", "-qm", "i")
    return r_dir, run_mod


def host(run, tid, cwd, body, opts=None):
    r = run.host_only_reason(tid, opts or {}, str(cwd), body)
    return None if r is None else r["kind"]


def test_a_read_prohibition_does_not_pin_a_host_path(_hostpinsfp1231_repo):
    r_dir, run = _hostpinsfp1231_repo
    assert host(run, "fix-1", r_dir, "Do not read /etc/hosts; fix f.\n") is None
    assert host(run, "fix-1", r_dir, "Read /etc/hosts; fix f.\n") is None, "/etc is on every box: a read mention is not a pin"
    assert host(run, "fix-1", r_dir, "Do not read /usr/bin/env; fix f.\n") is None


def test_a_path_only_mentioned_incidentally_does_not_pin_a_read_only_scan(_hostpinsfp1231_repo):
    r_dir, run = _hostpinsfp1231_repo
    assert host(run, "rv-1", r_dir, "Review f; see also ~/other-repo.\n") is None, "an incidental home path mention is no need"
    assert host(run, "rv-1", r_dir, "Review f; Write ~/reports/rv.md.\n") == "writes a host path", "a read-only review's written report stays on the host"
    assert host(run, "rv-1", r_dir, "Review f; Read ~/secrets/k.md.\n") in ("writes a host path", "brief names host path"), "a read need of a host path stays on the host"
    (_hostpinsfp1231_pathlib.Path.home() / "secrets").mkdir(exist_ok=True)
    (_hostpinsfp1231_pathlib.Path.home() / "secrets" / "k.md").write_text("s")
    assert host(run, "rv-1", r_dir, "Review f; read ~/secrets/k.md fully.\n") in ("writes a host path", "brief names host path"), "an existing secret the scan reads stays pinned"
    assert host(run, "rv-1", r_dir, "Review f; Do not read ~/secrets/k.md.\n") is None, "a read prohibition unpins even a secret"


def test_a_ref_reading_scan_unpins_when_the_mirror_holds_every_branch(_hostpinsfp1231_repo, monkeypatch):
    r_dir, run = _hostpinsfp1231_repo
    pf = _hostpinsfp1231_sys.modules.get("swarm.boxes.pins") or pins
    mf = _hostpinsfp1231_sys.modules.get("swarm.boxes.mirror") or mirror
    home = r_dir.parent
    sha = _hostpinsfp1231_git(r_dir, "rev-parse", "HEAD")
    rel = str(r_dir.relative_to(home))

    def fake_git(top, *a, **k):
        if "refs/heads" in a: return f"{sha} main\n"
        return ""
    monkeypatch.setattr(mf, "manifest", lambda ssh: {"repos": {rel: {"head": sha, "refs": {"main": sha}}}})
    monkeypatch.setattr(run, "git", fake_git)
    monkeypatch.setattr(run._worker, "git", fake_git)
    assert host(run, "hunt-refs-20261231", r_dir, "Run git for-each-ref and report.\n") is None
    assert host(run, "fix-1", r_dir, "Run git for-each-ref and report.\n") == "brief reads all refs", "a build brief keeps the ref pin"
    _hostpinsfp1231_git(r_dir, "tag", "v1")

    def fake_tag(top, *a, **k):
        if "refs/heads" in a: return f"{sha} main\n"
        if "refs/tags" in a: return "refs/tags/v1\n"
        return ""
    monkeypatch.setattr(run, "git", fake_tag)
    monkeypatch.setattr(run._worker, "git", fake_tag)
    assert host(run, "hunt-tags-20261231", r_dir, "Run git for-each-ref and report.\n") == "brief reads all refs", "tags the mirror does not hold keep the pin"
    monkeypatch.setattr(run, "git", fake_git)
    monkeypatch.setattr(run._worker, "git", fake_git)
    assert host(run, "hunt-refs-20261231", r_dir, "git stash list check.\n") == "brief reads all refs", "stash reads keep the pin"
