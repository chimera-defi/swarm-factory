"""Slot lending, host pins and what a box is sent: the rules behind the idle-slot and box-share numbers in swarm pulse."""
import contextlib, datetime as dt, os, pathlib, sqlite3, subprocess, sys, threading, time

import pytest

from conftest import lane, mkrepo, point_root, write_routing

from swarm.addons import pulse
from swarm.core import claim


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
        monkeypatch.setattr(r, name, val)
    monkeypatch.setattr(r, "paid_halted", lambda l: False); monkeypatch.setattr(r, "live_ok", lambda l: False)
    return r


def test_a_lane_borrows_only_what_others_cannot_use(lanes):
    r = lanes
    assert r.slot_cap("work") == 4, "every lane may still find work: shares hold"
    r.look_after["idle"] = time.time() + 60
    assert r.slot_cap("work") == 7, "10 total - 6 running - 1 kept for busy = 3 lent"
    r.active["work"] = 7
    assert r.slot_cap("work") == 7, "the total and busy's share are never lent"
    r.look_after.clear(); assert r.slot_cap("work") == 7 and r.slot_cap("idle") == 4, "the owner gets its share back first"

    r.look_after.clear(); r.active["work"] = 4; r.gated["idle"] = ("plan meter", time.time() + 45)
    assert r.slot_cap("work") == 7, "a lane at its meter lends its share too"


def test_a_pool_lane_may_borrow(lanes, monkeypatch):
    r = lanes
    r.R["lanes"]["work"]["pool"] = "go"; r.look_after["idle"] = time.time() + 60
    monkeypatch.setattr(r, "used_up", lambda *a: False); monkeypatch.setattr(r, "pool_yield_targets", lambda *a: set()); monkeypatch.setattr(r, "eff_cap", lambda l: r.cap[l])
    assert r.pool_yield("work") is False
    r.active["work"] = 7; assert r.pool_yield("work") is True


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
    r.look_after["idle"] = time.time() + 60
    assert r.slot_cap("paid") == 1
    for key in ("work", "work-outage"):
        r.backoff[key] = 900; assert r.slot_cap("work") == 4; r.backoff.clear()
    r.active["work"] = r.cap["work"] = 2; assert r.slot_cap("work") == 2, "still climbing back after a cut"
    r.cap["busy"] = 0; assert r.slot_cap("busy") == 0


@pytest.fixture
def repo(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"; r_dir = home / "repo"; r_dir.mkdir(parents=True); monkeypatch.setenv("HOME", str(home))
    st = swarm_stack({})
    run_mod = st.load("run")
    git(r_dir, "init", "-q", "-b", "main"); (r_dir / "f").write_text("x"); git(r_dir, "add", "f"); git(r_dir, "commit", "-qm", "i")
    git(r_dir, "checkout", "-qb", "wt/fix-1"); (r_dir / "f").write_text("y"); git(r_dir, "commit", "-qam", "fix"); git(r_dir, "checkout", "-q", "main")
    (home / "notes.md").write_text("plain"); (home / "secrets").mkdir(); (home / "secrets" / "k.md").write_text("s")
    return r_dir, run_mod


def test_a_host_pin_holds_only_with_a_need(repo):
    repo_dir, run = repo
    need = lambda tid, body, **o: run.host_need(tid, str(repo_dir), body, {"where": "host", **o})
    home = repo_dir.parent
    assert need("rv-a", "Review branch wt/fix-1, local to this host.") == ""
    assert need("rv-b", f"Read {home}/notes.md") == "", "a review's box gets a copy"
    assert need("fix-b", "Fix f.") == "changes files", "only a review loses its pin"
    assert need("rv-c", f"Read {home}/secrets/k.md") == "names a host path"
    assert need("rv-d", f"Write {home}/out.tsv") == "writes a host path"
    (repo_dir / "state.db").write_text("x"); (repo_dir / ".git/info/exclude").write_text("state.db\nheld/\n"); (repo_dir / "held").mkdir(); (repo_dir / "held/x.md").write_text("x"); outside = home.parent / "log"; outside.write_text("x")
    for body in ("Run systemctl --user status x", "git fetch origin first", "Read $HOME/notes.md", "Count rows in state.db", "Read ./state.db", "Read the briefs in held/", f"Read {outside}", "You own landing: git merge --no-ff x"):
        assert need("rv-e", body), body
    assert need("rv-g", "x", host_why="needs the GPU") == "needs the GPU"


def test_a_brief_that_needs_live_files_stays_on_the_host(repo):
    repo_dir, run = repo
    (repo_dir / "state.db").write_text("x"); (repo_dir / "queue").mkdir()
    needs = lambda tid, body: run.host_file_brief({"id": tid, "cwd": str(repo_dir), "brief": body}, (str(repo_dir), str(repo_dir), None, None))
    assert needs("count-1", "Count rows in `state.db`.") and needs("rv-1", "Row 784\n\nwhere: host. Count the rows.")
    assert not needs("fix-1", "Fix f and queue/ and new.db.") and not needs("rv-1", "Review: does it read state.db once?")


def test_nothing_private_reaches_a_box(repo):
    repo_dir, run = repo
    home = repo_dir.parent; (home / "private").mkdir()
    for name, text in ((".netrc", "machine a login b"), (".npmrc", "x"), ("a.toml", 'api_key = "abcdefghijklmnop"'), ("b.txt", "glpat-abcdefgh"), ("private/n.md", "x"), ("c.txt", "password hunter2"),
                       ("prod.env", "A=1"), ("secrets.py", "x"), ("f.py", 'SECRET_KEY = "abcdef123456"'), ("h.py", 'JWT_SECRET: str = "abcdefgh123456"'), ("i.py", 'DB_PASS = "hunter2xyz"'), ("g.md", "AWS_SECRET_ACCESS_KEY=abcdef123456"), ("d.yaml", "db_password: hunter2xyz"), ("e.json", '{"PASSWD": "hunter2xyz"}')):
        (home / name).write_text(text); assert not run.box_ships_file(home / name), name
    for name, ok in ((".sessions", True), (".claude/worktrees", True), (".claude/projects", False), (".config", False)):
        (home / name).mkdir(parents=True); (home / name / "r.md").write_text("plain"); assert run.box_ships_file(home / name / "r.md") is ok, name


def test_a_box_gets_every_branch_the_brief_names(repo):
    repo_dir, run = repo
    tip = git(repo_dir, "rev-parse", "wt/fix-1")
    assert run.box_branches("Rule on wt/fix-1 and no/such-branch.", str(repo_dir)) == ["main", "wt/fix-1"]
    assert run.box_branches("git diff main...wt/fix-1", str(repo_dir)) == ["main", "wt/fix-1"]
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
    s = pulse.slot_stats(con, tmp_path, {"schedule": {"total": 2}, "lanes": {"a": {"cap": 2}}}, now)
    assert s["h1"] == (1.0, 20) and s["h24"] == (1.0, 20), "one of two slots ran in the 20 minutes the second job waited"
    assert "1h 1.0/2 (50% LOW)" in pulse.slot_line(s, now.timestamp())
    s = pulse.slot_stats(con, tmp_path, {"schedule": {"total": 30}}, now)
    assert "1h 1.0/2 (50% LOW)" in pulse.slot_line(s, now.timestamp()), "28 slots no brief waited for are not counted as missed"


def test_a_ref_listing_brief_a_box_cannot_see_stays_on_the_host(repo):
    repo_dir, run = repo
    need = lambda body: run.host_file_brief({"id": "fx-a", "cwd": str(repo_dir), "brief": body})
    for body in ("List every branch: git for-each-ref refs/heads.", "Inventory: git branch -a, then report.",
                 "git show-ref | count", "git stash list first", "rev-list --all"):
        assert need(body), body
    for body in ("List: git for-each-ref --no-merged=origin/main 'refs/heads/lane/*' (skip rv*).",
                 "Create git branch lane/new on main.", "Review wt/fix-1."):
        assert not need(body), body


def test_a_forbidden_file_is_neither_needed_nor_written(repo):
    repo_dir, run = repo
    (repo_dir / "STATUS.tsv").write_text("x\n")
    need = lambda body: run.host_file_brief({"id": "fx-a", "cwd": str(repo_dir), "brief": body})
    for body in ("Rules: change no code and no live state (queue/, out/, STATUS.tsv).", "- Never touch queue/, STATUS.tsv, releases/; fix it."):
        assert not need(body), body
    for body in ("Never edit code; count the rows of STATUS.tsv.", "Do not change anything, read STATUS.tsv and report."):
        assert need(body), body
    assert claim.write_files({}, "Do not touch merge.py or archive.py: another job is editing them. Edit run.py.") == {"run.py"}
    assert claim.write_files({}, "Write it under /home/x/.local/share/trial/blood-1") == set()


def test_a_runtime_name_pins_a_swarm_build_unless_every_mention_is_about_code(repo):
    repo_dir, run = repo
    for name in ("STATUS.tsv", "telemetry.db", "landed.txt", "train.json"): (repo_dir / name).write_text("x\n")
    need = lambda body: run.host_file_brief({"id": "fx-a", "cwd": str(repo_dir), "brief": body})
    code = ("Refactor: same STATUS.tsv lines, same brief text.", 'Drop the "telemetry.db" literal in land_share.py.',
            "One STATUS.tsv reader in core/history.", "Edit nothing under queue/, nor out/, STATUS.tsv.",
            'Remove the `"STATUS.tsv"` and `"landed.txt"` filename literals.', 'You MUST NOT hardcode `"STATUS.tsv"` or `"telemetry.db"`.')
    data = ("Read STATUS.tsv and report.", "Summarize telemetry.db.", "Find the slowest lane in telemetry.db.",
            "Audit landed.txt and report stale rows.", "Fix the failures listed in STATUS.tsv.", "Data: telemetry.db",
            "Get the last 24h of jobs out of telemetry.db.", "Load train.json and fit the classifier.", "Train the model on train.json.",
            "Verify the counts against telemetry.db.", "Read the following file and report:\ntelemetry.db", "STATUS.tsv: report every row with exit 1.",
            "In telemetry.db table jobs, over the last 1000 rows these are often empty.", "Table jobs in telemetry.db, 48 hours.",
            "Confirm each against train.json and done/ before changing code.", "Top cause in the last 24 h of STATUS.tsv.",
            "One STATUS.tsv reader in core/history. Then list the slow rows of STATUS.tsv.")
    for body in code + data: assert need(body), body   # not the swarm repo: every name is that repo's own file
    (repo_dir / "src/swarm/boxes").mkdir(parents=True); (repo_dir / "src/swarm/boxes/offload.py").write_text("x\n")
    run.live_file_named.cache_clear()
    for body in code: assert not need(body), body
    for body in data: assert need(body), body


def test_box_cost_line_shows_pace_days_left_and_cost_per_landed_job(tmp_path, monkeypatch):
    from swarm.boxes import agent37
    monkeypatch.setitem(pulse.PULSE, "sandbox_a37", agent37)
    now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
    con = sqlite3.connect(":memory:"); con.execute("CREATE TABLE jobs (where_run, ended, landed)")
    con.executemany("INSERT INTO jobs VALUES ('box',?,?)", [(pulse.iso(now), 1), (pulse.iso(now), 0)])
    (tmp_path / "provider_costs.tsv").write_text("2026-12-23T11:00\tagent37\tspend_7d_usd\t14\tx\n2026-12-23T11:00\tagent37\tbalance_usd\t60\tx\n")
    line = pulse.offload_line(pulse.offload_stats(con, tmp_path, {}, now, 4)).splitlines()[1]
    assert "$60 a month (target $50, OVER), balance lasts 30 days | $7.0000 a job, $14.000 a landed job" in line


def test_devin_load_floor(swarm_stack, monkeypatch):
    st = swarm_stack({"devin": lane(tool="devin", model="swe-2-1", gateway="devin", cap=4),
                      "devinhaiku": lane(tool="devin", model="haiku", gateway="devin", cap=4),
                      "free": lane(tool="opencode", model="f/m", gateway="g", cap=4)},
                     tick={"offload_load": 1e9, "offload_jobs": 99, "daily_usd": 10, "devin_floor": 3})
    r = st.load("run")
    monkeypatch.setattr(r, "host_busy", lambda: True)
    monkeypatch.setattr(r, "mem_avail", lambda: 8_000_000)
    r.active.update(devin=1, devinhaiku=1)
    assert r.host_hold("devin") is False and r.host_hold("free") is True
    r.active["devinhaiku"] = 2
    assert r.host_hold("devin") is True, "three devin jobs running: the load hold applies again"
    monkeypatch.setattr(r, "host_jobs_max", lambda: 8)
    monkeypatch.setattr(r, "host_reserved", lambda: 0)
    assert r.host_slot("devin", "third") is True, "the third job, already counted in active, does not count against itself"
    r.active["devinhaiku"] = 3
    assert r.host_slot("devin", "fourth") is False, "a fourth is held"
    r.active.update(devin=0, devinhaiku=0)
    monkeypatch.setattr(r, "mem_avail", lambda: 1_000_000)
    assert r.host_hold("devin") is True, "low memory still holds"


def test_haiku_pin_takes_at_once_and_other_lanes_leave_it_alone(swarm_stack, monkeypatch):
    st = swarm_stack({"haiku": lane(tool="claude", model="haiku", gateway="claude", cap=1),
                      "deepseek": lane(tool="opencode", model="ds/m", gateway="ds", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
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
    st = swarm_stack({"haiku": lane(tool="claude", model="haiku", gateway="claude", cap=1),
                      "free": lane(tool="opencode", model="f/m", gateway="g", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_busy", lambda: True)
    monkeypatch.setattr(r, "mem_avail", lambda: 9_000_000)
    monkeypatch.setattr(r, "stuck_s", lambda now=None: 31)
    assert not r.host_hold("haiku") and r.host_hold("free")
    monkeypatch.setattr(r, "mem_avail", lambda: 1_000_000)
    assert r.host_hold("haiku"), "low memory still holds"
    monkeypatch.setattr(r, "mem_avail", lambda: 9_000_000)
    monkeypatch.setattr(r, "stuck_s", lambda now=None: 5)
    assert r.host_hold("haiku")
    assert r.stall_s("rv-x") == 900 and r.stall_s("x") == 300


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
    cwd = tmp_path / "cwd"; cwd.mkdir()

    r.busy[0] = True
    assert r.host_wait("hostfile", {}, str(cwd), f"read {home}/reference.py"), "a host-file brief waits for a host slot instead of being taken and given back"
    assert not r.host_wait("quick", {}, str(cwd), "do the thing"), "an ordinary brief does not wait"
    r.busy[0] = False
    assert not r.host_wait("hostfile", {}, str(cwd), f"read {home}/reference.py"), "no wait while the host has room"


def test_oom_gate_mem_cap_and_host_mem_ok(swarm_stack, monkeypatch):
    st = swarm_stack({"free": lane()})
    r = st.load("run")
    assert r.mem_cap_kb("2G") == 2 * 1024 * 1024, r.mem_cap_kb("2G")
    assert r.mem_cap_kb("512M") == 512 * 1024
    assert r.mem_cap_kb("1073741824") == 1024 * 1024   # a plain byte count
    assert r.mem_cap_kb("") is None and r.mem_cap_kb(None) is None

    cap = r.mem_cap_kb("2G")
    monkeypatch.setattr(r, "mem_avail", lambda: 1000)   # nearly nothing free
    assert not r.host_mem_ok("2G"), "a start with no headroom must hold"
    monkeypatch.setattr(r, "mem_avail", lambda: cap + r.MEM_RESERVE_KB)
    assert r.host_mem_ok("2G"), "exactly cap + reserve is enough"
    monkeypatch.setattr(r, "mem_avail", lambda: cap + r.MEM_RESERVE_KB - 1)
    assert not r.host_mem_ok("2G")
    monkeypatch.setattr(r, "mem_avail", lambda: None)   # no reading: never block on doubt
    assert r.host_mem_ok("2G")
    assert r.host_mem_ok("not-a-size")   # unparsable cap: never block on doubt


def test_take_box_skip_hostfile_and_non_git_cwd(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"free": lane(cap=3)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda lane: False)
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
        r.running.clear(); r.tried.clear(); r.paused.clear(); r.cooling.clear()
        r.skip_by.clear(); r.active["free"] = 0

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
    r.active.update({k: 0 for k in r.active})
    assert "pub" in r.pool_fair("ahead", time.time())[3], "the public-only peer is the starved one"
    f = st.root / "queue" / "b1.md"
    f.write_text(f"cwd: {repo}\nlane: any\nDo the thing and test it.\n")
    os.utime(f, (time.time() - 300,) * 2)
    assert r.take("ahead")["id"] == "b1"


def test_a_pay_as_you_go_lane_takes_nothing_while_a_plan_lane_is_only_held_by_host_load(swarm_stack, monkeypatch):
    go = lane(model="opencode-go/deepseek-v4", gateway="go", cap=2, pool="dsflash", reset="daily", budget_jobs=5000, quota_target=1.0)
    payg = lane(model="opencode/deepseek-v4-flash", gateway="zen", pool="dsflash", reset="daily", fallback=True)
    st = swarm_stack({"godeepseek": go, "deepseek": payg})
    r = st.load("run")
    monkeypatch.setattr(r, "plan_used", lambda name: 0.0)
    monkeypatch.setattr(r, "host_busy", lambda: True)
    monkeypatch.setattr(r, "go_ok", lambda: True)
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
    monkeypatch.setattr(r, "api_key", lambda *a, **k: "testkey")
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
            end = time.time() + 10
            while len(slots.waiters) < n and time.time() < end: time.sleep(0.01)
            assert len(slots.waiters) == n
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
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(os, "getloadavg", lambda: (20.0, 0.0, 0.0))
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: False)
    r.active["free"] = 0; r.look_after.clear(); r.start_due.clear()
    assert worker._claim("free", "g") is None, "every box is busy: the hold stands"
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    r.look_after.clear(); r.start_due.clear()
    task = worker._claim("free", "g")
    assert task and task["id"] == "fix-1" and task["box_only"]
    assert "host" not in r.start_due, "a box start does not use up the host's start gap"
    r.active["free"] = 0


def _offload(r, tree):
    task = {"id": "fix-1", "cwd": tree[0], "brief": "Fix the parser bug in a.txt and commit.\n", "opts": {}}
    return r.offload("free", task, tree, task["brief"], 60)


def test_a_box_that_gives_no_work_is_retried_once_then_left_to_the_host_not_called_ok(boxed, monkeypatch):
    r, tree = boxed
    calls = []

    def once(name, task, tree, log, fresh, **kw):
        calls.append(fresh)
        log.write_text("sandbox agent37 box rc=0\nREPORT: done, no notes\n")
        return "ok", "kept", log.name

    monkeypatch.setattr(r, "sandbox_once", once)
    assert _offload(r, tree) is None and calls == [False, True]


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
    task = {"id": jid, "cwd": tree[0], "brief": brief, "opts": {}}
    got = r.offload("free", task, tree, brief, 60)
    assert got and got[0] == "ok" and calls == [False] and not r.BOX_FAILS, (got, calls, r.BOX_FAILS)


def test_a_full_box_pool_holds_the_brief_without_charging_it_a_failure(boxed, monkeypatch):
    r, tree = boxed
    def once(*a, **kw):
        raise RuntimeError("HTTP 409 instance_limit_reached")

    monkeypatch.setattr(r, "sandbox_once", once)
    assert _offload(r, tree)[0] == "held" and not r.BOX_FAILS


@pytest.mark.parametrize("where, result", [("sandbox", "fail sandbox"), ("sandbox-or-local", None)])
def test_a_failed_sandbox_job_runs_on_the_host_only_if_the_brief_allows_it(boxed, monkeypatch, where, result):
    r, tree = boxed
    def once(*a, **kw):
        raise RuntimeError("box died")

    monkeypatch.setattr(r, "sandbox_once", once)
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


def test_a_lane_whose_key_may_not_leave_the_host_is_never_sent_to_a_box(boxed, monkeypatch):
    r, tree = boxed
    monkeypatch.setitem(r.R, "lanes", {"free": lane(key="/nonexistent", offload_key=False)})
    monkeypatch.setattr(r, "sandbox_once", lambda *a, **k: pytest.fail("the job reached a box"))
    assert _offload(r, tree) is None


def test_pinned_only_lane_takes_only_pinned_briefs_and_any_picks_healthy_lane(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"pin": lane(model="p/m", gateway="p", cap=1, pinned_only=True), "free": lane(model="f/m", gateway="f", cap=1)})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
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
    monkeypatch.setattr(os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    r.HOST.clear()
    assert r.offload_why("gw") == "" and r.offload_why("bo") == "boxes-only lane" and r.offload_why("norm") == ""
    monkeypatch.setattr(os, "getloadavg", lambda: (5.0, 5.0, 5.0))
    assert r.offload_why("norm") == "load"
    monkeypatch.setattr(os, "getloadavg", lambda: (0.1, 0.1, 0.1))
    r.HOST.update({"a", "b"})
    assert r.offload_why("norm") == "host jobs"
    r.HOST.clear()


def test_put_key_delivers_only_via_key_file_and_raises_on_failure(swarm_stack, monkeypatch):
    st = swarm_stack({"k": lane(key="/nonexistent", base_url="https://api.example.test", offload_key=True)})
    r = st.load("run")
    from swarm.boxes import offload as off
    sent = []
    monkeypatch.setattr(r, "api_key", lambda *a, **k: "sk-secret-value")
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
            "hamster": lane(tool="hamster", model="h/m", gateway="h", privacy="public", cap=2),
            "free": lane(tool="opencode", model="f/m", gateway="g", privacy="public", cap=2),
        },
        repos={"safe": [str(repo)]},
    )
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    r.running.clear()
    r.active.update({k: 0 for k in r.active})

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
