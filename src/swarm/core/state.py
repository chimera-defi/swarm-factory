"""The ops loop duty bodies; every hook arrives in env."""
import logging
from swarm.core import brief as _brief, config as _config, settings as _settings, task as _task
from swarm.core.paths import CHAIN, fit_id, review_retry_id, review_retry_tail, review_stem_matches
import datetime, fcntl, hashlib, itertools, json, os, pathlib, re, shutil, sqlite3, subprocess, sys, tempfile, time
_DB = "telemetry" + ".db"   # named apart so this module never writes the owner's file name
_LANDED_TXT = "landed" + ".txt"
_LIVE = [None, 0.0, None]   # (lister, read at, names); a failed listing is not kept
UNREVIEWED_PER_RUN = 8   # bound: a full sweep queues this many reviews, so the build lanes are not starved (195 in the 12-22 one-off)
UNREVIEWED_CHAIN = re.compile(r"(-again|-redo|-cont|-retry|-rq|-\d{6,})+(?=-swarm$|$)")
NOT_CODE = re.compile(r"(?:^|/)(?:docs/|test_[^/]*\.py$|[^/]*\.(?:md|tsv)$)")
LANDING_INTERVAL_S = 30 * 60
RESTART_DEFERRALS = 3   # after this many passes in a row the drain runs anyway: on a busy queue some job is always young
ARCHIVE_MAX = 50 * 1024 * 1024
NOTIFY_GAP_S = 12 * 3600
BRIEF_FIX = {"review_id_collision": "rename the review id or review that job in its repo", "cwd_missing": "point cwd: at an absolute directory that exists", "brief_too_large": "shorten it or pin a lane with a bigger brief_max (repeated context goes to a file)", "empty_task": "write the task: what to change and the check to run", "vague_pin": "use lane: any, or a lane that exists", "no_check": "name the one narrow check to run and the file it must produce", "missing_output": "name the output with paths: or collect:", "bad_format": "line 1 cwd: /absolute/dir, line 2 lane: any|NAME, then the task; close any --- frontmatter", "bad_id": "use an id matching [A-Za-z0-9][A-Za-z0-9._-]* with no '--'", "duplicate": "use a new id; queue, taken or done already holds this id"}

def health(st, *, env):
    """Keep services and timers up and LAND_READY fresh; report STUCK, red lanes and meters."""
    fixed = []
    if not (env.ROOT / "STOP").exists():
        for unit in _settings.get("ops.units"):
            if env.paused() and "nudge" in unit: continue
            if env.run("systemctl", "--user", "is-active", unit)[1] != "active":
                if not env.DRY: env.run("systemctl", "--user", "start", unit)
                state = env.run("systemctl", "--user", "is-active", unit)[1]
                fixed.append(f"started {unit} ({state})")
                if state != "active": env.flag(st, f"{unit} is {state} and would not start")
    else: env.flag(st, "swarm/STOP is set: nothing starts")
    f = env.land_ready_file(env.ROOT)
    if not f.exists() or time.time() - f.stat().st_mtime > 2700:
        env.swarm("land")
        if env.paused(): fixed.append("refreshed LAND_READY; owner nudge paused (NO_NUDGE)")
        elif env.swarm("nudge")[0] == 0: fixed.append("refreshed LAND_READY, nudged owners")
        else: fixed.append("refreshed LAND_READY")
    rows = list(env.sw.status_rows(2, True))
    fails = sum(r[3].startswith("fail") for r in rows if len(r) > 3)
    stuck = len(env.read(env.ROOT / "STUCK.md").strip().splitlines())
    if stuck > st.get("stuck", stuck): env.flag(st, f"STUCK grew {st['stuck']}->{stuck}: swarm/STUCK.md")
    st["stuck"] = stuck
    R = env.sw.load()
    for lane in R.get("tick", {}).get("never_park", []):
        ok, done = env.sw.lane_rate(rows, lane)
        if (R["lanes"].get(lane) or {}).get("cap") and done >= 6 and ok * 2 < done: env.flag(st, f"{lane} {ok}/{done} ok: swarm doctor {lane}")
    meters = [l for l in env.read(env.ROOT / "METERS.md").splitlines() if l and not l.startswith("#")][-2:]
    env.runway_flags(st, env.read(env.ROOT / "provider_costs.tsv"))
    invbad = []
    for name, line in env.invariants().items():
        env.flag(st, line, key=f"inv-{name}-{time.strftime('%Y-%m-%d', time.gmtime())}"); invbad.append(f"{name}: {line}")
    r, l24, x = env.land_table()
    st["land"] = {"ready": r, "landed24": l24, "resrb": x, "at": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())}
    st.setdefault("land_before", dict(st["land"]))
    return (f"queue {len(list((env.ROOT / 'queue').glob('*.md')))}; fails 2h {fails}; STUCK {stuck}; {'; '.join(fixed) or 'units up'}; "
            f"{'; '.join(meters)}; inv {' | '.join(invbad) or 'ok'}; {env.land_rate_line((r, l24, x))} resrb{x}")

def land_table(*, env):
    """Ready count, landed in 24 h and res-/rb- job count."""
    ready = 0
    try: ready = sum(1 for l in env.read(env.land_ready_file(env.ROOT)).splitlines() if l.split("\t")[5:6] == ["READY"])
    except Exception as exc: logging.getLogger(__name__).debug("ready count failed: %s", type(exc).__name__)
    landed24 = 0
    try:
        if env.telemetry_file(env.ROOT).exists():
            con = env.tele().connect(ro=True)
            try:
                since = datetime.datetime.fromtimestamp(time.time() - 86400, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
                landed24 = con.execute("SELECT coalesce(sum(landed),0) FROM jobs WHERE ended>=?", (since,)).fetchone()[0] or 0
            finally: con.close()
    except Exception as exc: logging.getLogger(__name__).debug("landed24 query failed: %s", type(exc).__name__)
    resrb = 0
    for d in ("queue", "taken"):
        try: resrb += sum(1 for p in (env.ROOT / d).glob("*.md") if p.name.startswith(("res-", "rb-")))
        except OSError: pass
    return ready, landed24, resrb

def land_rate_line(land=None, *, env):
    """READY and landed in 24 h, against ops.land_target when one is set."""
    ready, landed24, _resrb = land or env.land_table()
    target = _settings.get("ops.land_target")
    aim = f" target {target} {landed24 * 100 // target}% of target" if target > 0 else ""
    return f"land rate {landed24}/24h{aim}, READY {ready}"

def invariants(*, env):
    """{name: failing line} for every broken invariant."""
    out = {}
    try:
        max_old, hours, old = _settings.get("ops.ready_max"), 2.0, 0
        for l in env.read(env.land_ready_file(env.ROOT)).splitlines() if max_old else ():
            r = l.split("\t")
            if len(r) > 5 and r[5] == "READY":
                t = env.git(env.ROOT / "work" / r[1].removeprefix("lane/").removesuffix("-swarm"), "log", "-1", "--format=%ct")
                if t and time.time() - int(t) > hours * 3600: old += 1
        if max_old and old >= max_old: out["ready-old"] = f"LAND_READY {old} READY rows older than {hours:g} h, cap {max_old}"
    except Exception as exc: logging.getLogger(__name__).debug("ready-old invariant failed: %s", type(exc).__name__)
    try:
        min_m = _settings.get("ops.land_target")
        mt = env.merge_train._state(env.ROOT).get("merged_today", {}) or {}
        merges = len(mt.get("branches", [])) if mt.get("date") == time.strftime("%Y-%m-%d", time.gmtime()) else 0
        p = env.landed_file(env.ROOT)
        if p.exists() and time.time() - p.stat().st_mtime <= 86400: merges += 1
        if merges < min_m: out["merges"] = f"merges 24 h {merges} < {min_m} (train merged_today + {_LANDED_TXT} mtime)"
    except Exception as exc: logging.getLogger(__name__).debug("merges invariant failed: %s", type(exc).__name__)
    try:
        max_d, dropped, rows24 = 0, [], list(env.sw.status_rows(24))
        for r in rows24:
            if len(r) < 4 or r[2] in ("-", ""): continue
            state = r[3]
            reason = r[4] if state == "stopped" and len(r) > 4 else ""
            kill = reason in ("requeued", "cont queued") or re.search(r"rc=-(9|15)\b", state) or state == "fail rc=137"
            if state == "dropped" and re.search(r"restart", " ".join(r[4:7]), re.I): dropped.append(r[2]); continue
            if not kill: continue
            # A saved original in done does not prove its promised continuation exists.
            names = (r[2] + "-cont",) if reason == "cont queued" else (r[2], r[2] + "-cont")
            back = any((env.ROOT / d / f"{name}.md").exists() for name in names for d in ("queue", "taken", "done"))
            if not back: dropped.append(r[2])
        if len(dropped) > max_d: out["dropped-restart"] = f"dropped on restart 24 h {len(dropped)} > {max_d}: {', '.join(dropped[:3])}"
    except Exception as exc: logging.getLogger(__name__).debug("dropped-restart invariant failed: %s", type(exc).__name__)
    return out

def boxload_read(runner=None):
    """The job server's load15/cores/disk-use%/mem-avail over ssh, or None when it fails; runner injects the ssh call (tests)."""
    host, key = _config.site("box_host"), _config.site("box_key")
    if not host and not runner: return None
    ssh = ["ssh", *(["-i", os.path.expanduser(key), "-o", "IdentitiesOnly=yes"] if key else []), "-o",
           "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR", host,
           "cat /proc/loadavg; echo @@C@@; nproc; echo @@D@@; df -P / | tail -n1; echo @@M@@; free -m | awk '/^Mem:/{print $7}'"]
    try:
        r = runner(ssh) if runner else subprocess.run(ssh, capture_output=True, text=True, timeout=25, stdin=subprocess.DEVNULL)
        if r.returncode != 0: return None
        lines = r.stdout.splitlines()
        return float(lines[0].split()[2]), int(lines[2]), float(lines[4].split()[4].rstrip("%")), int(lines[6])
    except (OSError, subprocess.SubprocessError, IndexError, ValueError): return None

def _box_alarm(st, env, cause, text):
    """A job-server alarm: site.notify_cmd (or the log), and the coordinator session too, once per notify gap."""
    if not env.notify_once(st, cause, text): return
    owner, crss = _config.role("coordinator"), _settings.session_cli()
    if owner and crss: env.run(crss, "send", owner, text, timeout=60)

def boxload_line(st, now=None):
    """The job server's last hourly reading for swarm status (no ssh call); empty without a site.box_host."""
    s = st.get("boxload_seen")
    if not s: return "job server: no reading yet" if _config.site("box_host") else ""
    age = int(((time.time() if now is None else now) - s["at"]) // 60)
    return f"job server: disk {100 - s['disk_used']:.0f}% free, load15 {s['load15']:.2f} on {s['cores']} cores, mem {s['mem']} MB free; reading {age} min old"

def boxload_alarm(st, *, env, runner=None):
    """Health of the job server (site.box_host) on each 30-min ops tick: one alarm per condition inside the notify gap, twice-running unreachable counts."""
    if env.DRY or not (runner or _config.site("box_host")): return   # no box configured: nothing to watch
    now = time.time()
    if now - st.get("boxload_at", 0) < 1500: return
    got = boxload_read(runner)
    if got is None:
        n = st["boxload_unreach"] = st.get("boxload_unreach", 0) + 1
        if n >= 2: _box_alarm(st, env, "boxload-unreach", f"job server unreachable {n} runs in a row")
        return   # a failed read does not touch boxload_at: the next tick retries instead of freezing boxload_seen
    st["boxload_at"] = now
    st["boxload_unreach"] = 0
    load15, cores, use, mem = got
    st["boxload_seen"] = {"at": now, "load15": load15, "cores": cores, "disk_used": use, "mem": mem}
    if load15 > cores * 1.5:
        _box_alarm(st, env, "boxload-load", f"job server: 15-min load {load15:.2f} over cores {cores} x1.5 (mem {mem} MB free)")
    if use > 90:
        _box_alarm(st, env, "boxload-disk", f"job server: disk {100 - use:.0f}% free (mem {mem} MB free)")

def quota_probe_tick(st, *, env):
    """Hourly: read plan-lane usage APIs into dated METERS.md lines; no-API lanes go to NO_API.md (Chrome URLs)."""
    boxload_alarm(st, env=env)
    now = time.time()
    if now - st.get("quota_probe_at", 0) < 3300: return ""
    st["quota_probe_at"] = now
    out = env.qp.probe_run(env.ROOT, env.sw.load(), now=now, dry=env.DRY)
    return "" if out.startswith("up to date") else f"quota probe: {out}"

def live_ids(root):
    """Brief ids still queued, held or running; a groomed brief lives while the batch that carries it does."""
    live = {p.stem for d in root.glob("queue*") if d.name not in ("queue-merged", "queue-rejected") for p in d.glob("*.md")} | {p.stem for p in (root / "taken").glob("*.md")}
    try: rows = [l.split("\t") for l in (root / "queue-merged" / "INDEX.tsv").read_text(errors="replace").splitlines()]
    except OSError: rows = []
    return live | {r[1] for r in rows if len(r) > 1 and r[0] in live}

def _step_seconds(steps, name, t0):
    steps[name] = round(time.perf_counter() - t0, 3)
    return steps[name]


def _steps_line(steps):
    """Per-step seconds recorded by telemetry_tick as name=s pairs; '' when no step ran."""
    if not steps: return ""
    return " [" + ", ".join(f"{k}={v:.3f}s" for k, v in steps.items()) + "]"


def telemetry_tick(st, *, env):
    """Ingest rows and refresh scorecards; --dry changes nothing."""
    if env.DRY: return "dry: telemetry unchanged"
    tm = env.tele()
    steps = st["telemetry_steps"] = {}
    try:
        t0 = time.perf_counter(); n = tm.ingest(); _step_seconds(steps, "ingest", t0)
        t0 = time.perf_counter(); tm.observe(); _step_seconds(steps, "observe", t0)
        t0 = time.perf_counter(); nf = tm.ingest_failures(); _step_seconds(steps, "ingest_failures", t0)
        if hasattr(tm, "ingest_host"): tm.ingest_host()
        if hasattr(tm, "a37_busy_billed"): tm.a37_busy_billed()
        t0 = time.perf_counter()
        if lost := _task.close_gone(tm.db_path(env.ROOT), live_ids(env.ROOT)): env.flag(st, f"{len(lost)} job(s) ended without a result: {', '.join(lost[:8])}")
        _step_seconds(steps, "close_gone", t0)
        con, day = tm.connect(ro=True), time.strftime("%Y-%m-%d", time.gmtime())
        t0 = time.perf_counter()
        try: alarms = tm.coverage_alarms(con)
        finally: con.close()
        _step_seconds(steps, "coverage_alarms", t0)
        for lane, line in alarms.items():
            if st.setdefault("coverage_alarm", {}).get(lane) != day:
                env.flag(st, line); st["coverage_alarm"][lane] = day
        try: env.scorecard.write_stats(env.ROOT)
        except (Exception, SystemExit) as e: print(f"stats: {type(e).__name__}: {e}", file=sys.stderr)
        if time.time() - st.get("failures_ts", 0) >= 6 * 3600:
            (env.ROOT / "FAILURES.tsv").write_text(tm.failures_report()); st["failures_ts"] = time.time()
        if time.time() - st.get("scorecard", 0) < 6 * 3600:
            return f"{n} jobs, {nf} failures in {_DB}" + _steps_line(steps)
        t0 = time.perf_counter(); line = env.scorecard.run(ingest=False, tele=tm); _step_seconds(steps, "scorecard", t0)
        t0 = time.perf_counter(); line += "; " + env.reports.run(tele=tm); _step_seconds(steps, "reports", t0)
        if not env.DRY: st["scorecard"] = time.time()
        return line + f", {nf} failures -> FAILURES.tsv" + _steps_line(steps)
    except sqlite3.OperationalError as e:   # a locked db is busy, not a broken duty to quarantine
        return f"busy: {_DB} {e}"

def sync_docs(st, *, env):
    """Lane lines in CLAUDE.md, staffing.md and the delegate skill follow the routing config."""
    f = env.routing.PATH
    if not f.exists(): return
    stamp = f.stat().st_mtime
    if st.get("routing") == stamp or env.DRY: return
    docs = [str(d) for d in (pathlib.Path(p.replace("~", str(env.HOME), 1)) for p in _config.site("routing_docs")) if "routing:begin" in env.read(d)]
    try:
        cfg = env.routing.load()
        for d in docs: env.reports.render_doc(d, cfg)
    except (Exception, SystemExit) as e: env.flag(st, f"routing doc failed: {e}")
    else: st["routing"] = stamp

def land(*, env):
    """The landing pass (swarm-train.timer): box tests take minutes each, no other duty waits for them."""
    from swarm.core.landing import state as landing_state
    try: lock = landing_state.hold_lock(env.ROOT / ".land.lock", wait=False)
    except OSError: return
    try:
        st = {**env.jload(env.ROOT / "train_state.json", {}), "exceptions": []}
        for duty in (env.train, env.restack):
            if line := env.guard_duty(st, duty): env.log_line(duty.__name__, line)
            env.keep_recent(st)
            env.put("train_state.json", json.dumps(st))
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN); lock.close()

def training(*, env):
    with open(env.ROOT / ".train.lock", "a") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError: return True
    return False

def groom_conf(conf=None, *, env):
    if conf is None:
        try:
            r = env.sw.load(); conf = r.get("groom", {}) if isinstance(r, dict) else {}
        except (Exception, SystemExit): conf = {}
    return env.queue_groom.groom_conf(conf)

def groom(st, dry=None, conf=None, now=None, *, env):
    """Run core/groom as a duty; NO_GROOM or DRAIN makes it dry-run only; one STATUS row per real run."""
    now = time.time() if now is None else now
    conf = env.groom_conf(conf)
    if dry is None: dry = env.DRY
    if (env.ROOT / "NO_GROOM").exists() or (env.ROOT / "DRAIN").exists(): dry = True
    def groom_flag(text):
        env.flag(st, text, key="groom-" + hashlib.sha1(text.encode()).hexdigest()[:10] + "-" + time.strftime("%Y-%m-%d", time.gmtime(now)))
    line = env.queue_groom.groom(env.ROOT, dry, conf, now=now, flag=groom_flag)
    if not dry: st["groomed"] = now
    return line

def groom_file(st, *, env):
    """Cheap queue-only file/rv batching every tick before dispatch duties queue more work."""
    conf = env.groom_conf()
    dry = env.DRY or (env.ROOT / "NO_GROOM").exists() or (env.ROOT / "DRAIN").exists()
    return env.queue_groom.file_only(env.ROOT, dry, conf, now=time.time()) or ""


def _wt_gitdir(w):
    """The worktree's git dir from its .git file (or directory), None when it is not a git worktree."""
    try:
        g = pathlib.Path(w) / ".git"
        if g.is_dir(): return g.resolve()
        if not g.is_file(): return None
        text = g.read_text(errors="replace").strip()
        if not text.startswith("gitdir:"): return None
        gd = pathlib.Path(text[7:].strip())
        if not gd.is_absolute(): gd = pathlib.Path(w) / gd
        return gd.resolve()
    except OSError:
        return None


def _groom_repos(root, cfg, *, env):
    """{repo basename: {absolute repo dirs}} from the work worktrees plus every landing repo."""
    repos = {}
    def add(p):
        if p and os.path.isdir(p):
            real = os.path.realpath(p); repos.setdefault(os.path.basename(real), set()).add(real)
    try: wts = list((root / "work").iterdir())
    except OSError: wts = []
    for w in wts:
        if not w.is_dir(): continue
        try:
            gd = _wt_gitdir(w)
            if gd is None or not gd.exists(): continue
            cf = gd / "commondir"
            common = (gd / cf.read_text(errors="replace").strip()).resolve() if cf.is_file() else gd.parent.parent if gd.parent.name == "worktrees" else gd
            add(str(common.parent) if common.name == ".git" else str(common))
        except OSError:
            continue
    for p in env.land_ready.listed_repos(cfg, root): add(p)
    return repos


def _wt_branch(wt):
    """Current branch of a worktree from its HEAD file ('HEAD' when detached), None when unreadable."""
    try:
        gd = _wt_gitdir(wt)
        if gd is None: return None
        head = (gd / "HEAD").read_text(errors="replace").strip()
    except OSError:
        return None
    if head.startswith("ref: "):
        ref = head[5:].strip()
        return ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else head
    return "HEAD" if head else None

def _reconcile_queued(root, repo, rid, *, env):
    """True when this repo already has a live reconcile brief (or today's): one per diverged repo, not one every tick."""
    slug = os.path.basename(os.path.realpath(repo)).lower()
    for d in ("queue", "taken"):
        for p in ((root / d).glob("*.md") if (root / d).is_dir() else ()):
            if "reconcile" not in p.stem.lower(): continue
            if p.stem == rid or re.search(rf"(?:^|-){re.escape(slug)}(?:-|$)", p.stem.lower()): return True
            if (m := re.search(r"(?m)^cwd:\s*(\S+)", env.read(p))) and os.path.realpath(os.path.expanduser(m[1])) == os.path.realpath(repo): return True
    return (root / "done" / f"{rid}.md").exists()

def _groom_mains(st, cfg, dry, now, *, env):
    """Per landing repo: fetch, then report ff-only (behind, clean), one reconcile brief (diverged) or the unpushed count (ahead). Never force, reset or push."""
    seen, made = [], []
    for repo in env.land_ready.listed_repos(cfg, env.ROOT):
        if not os.path.isdir(repo): continue
        name, main = os.path.basename(os.path.realpath(repo)), env.rebase.default_branch(repo)
        if not main or main == "HEAD" or main.startswith("origin/"): continue
        rc, remotes = env._gr(repo, "remote")
        if rc or "origin" not in (remotes or "").split(): continue
        if not dry:
            rc, msg = env._gr(repo, "fetch", "-q", "origin", timeout=120)
            if rc: env.flag(st, f"groom_unreviewed {name}: git fetch origin failed ({' '.join((msg or '').split())[:100]})"); continue
        rc, counts = env._gr(repo, "rev-list", "--left-right", "--count", f"{main}...origin/{main}")
        if rc: continue
        try: ahead, behind = (int(x) for x in counts.split()[:2])
        except (TypeError, ValueError): continue
        if not (ahead or behind): continue
        rc, status = env._gr(repo, "status", "--porcelain")
        if not ahead:
            if rc == 0 and not (status or "").strip(): env.flag(st, f"groom_unreviewed {name}: local {main} behind origin/{main} by {behind}, tree clean -> ff-only")
            else: seen.append(f"{name}: behind {behind}, tree dirty")
        elif not behind: env.flag(st, f"groom_unreviewed {name}: local {main} ahead of origin/{main} by {ahead} (unpushed)")
        else:
            rid = fit_id("reconcile-", f"{re.sub(r'[^a-z0-9._-]+', '-', name.lower()).strip('-')}-{time.strftime('%m%d', time.gmtime(now))}")
            if env._reconcile_queued(env.ROOT, repo, rid): seen.append(f"{name}: diverged {ahead}/{behind} (reconcile already queued)")
            elif dry: seen.append(f"dry: would queue {rid} for {name} diverged {ahead}/{behind}")
            elif env.add_brief(rid, f"cwd: {repo}\nlane: any\npri: 8\nby: groom-unreviewed\n"
                               f"Local {main} and origin/{main} have diverged: {ahead} commit(s) only local, {behind} only on origin. "
                               f"In your own worktree, branch from origin/{main}, bring in the local-only commits still wanted, and resolve every conflict keeping both intents "
                               f"(read the commits on each side before choosing). "
                               f"For any public repo, inspect EVERY file added anywhere in origin/{main}..{main} (`git log --name-status origin/{main}..{main}`), not just the final diff: "
                               f"drop or rebuild any commit that added private/internal content (even if later reverted) before pushing or opening a PR. "
                               f"Run the tests the merge touches, or the repo's suite when it is quick. "
                               f"Land it the normal way for this repo (reviewed PR or a visible merge). Never force, reset or push the shared checkout. "
                               f"Receipt: git rev-list --left-right --count {main}...origin/{main} = 0 0. Report in at most 25 lines.\n"):
                made.append(rid); seen.append(f"{name}: diverged {ahead}/{behind} (queued {rid})")
            else: env.flag(st, f"groom_unreviewed {name}: could not queue {rid} for diverged main {ahead}/{behind}")
    return seen, made

def groom_unreviewed(st, now=None, *, env):
    """Queue one rv brief per unreviewed ahead branch (bounded); report main drift."""
    with env.land_ready.lp.ref_pass():
        return _groom_unreviewed(st, now, env=env)


def _groom_unreviewed(st, now, *, env):
    now = time.time() if now is None else now
    dry = env.DRY or (env.ROOT / "NO_GROOM").exists() or (env.ROOT / "DRAIN").exists()
    try: cfg = env.sw.load()
    except (Exception, SystemExit): cfg = {}
    if not isinstance(cfg, dict): cfg = {}
    landing = cfg.get("landing") if isinstance(cfg.get("landing"), dict) else {}
    rows = [c for c in (l.split("\t") for l in env.read(env.land_ready_file(env.ROOT)).splitlines()) if len(c) > 3 and (c[3] == "none" or c[-1] == env.land_ready.CHANGED)]
    changed = {c[1] for c in rows if c[-1] == env.land_ready.CHANGED}
    repos = env._groom_repos(env.ROOT, landing)
    states, dropped = env.land_ready._job_states(env.ROOT), env.land_ready.dropped_branches(env.ROOT)
    landtxt = "".join(env.read(p) for d in ("queue", "taken") if (env.ROOT / d).is_dir() for p in sorted((env.ROOT / d).glob("land-*.md")))
    out, newest, info = {}, {}, []
    def rec(key, *val): out.setdefault(key, []).append(list(val))
    for c in rows:
        name, br = c[0], c[1]
        cands = sorted(repos.get(name, ()), key=lambda p: ("/work/" in p, len(p)))
        repo = next((p for p in cands if env.land_ready.lp._rev(p, f"refs/heads/{br}")), None)
        if not repo: rec("repo or branch not found", name, br); continue
        ts = int(env.git(repo, "log", "-1", "--format=%ct", br) or 0)
        k = (repo, env.UNREVIEWED_CHAIN.sub("", br))
        newest[k] = max(newest.get(k, (0, "")), (ts, br))
        info.append((name, br, repo, ts, k))
    todo, deferred, queued_rv = [], [], []
    for name, br, repo, ts, k in info:
        tid = br.removeprefix("lane/").removesuffix("-swarm")
        if br in dropped or states.get(tid) == "dropped": rec("already dropped", name, br); continue
        if env.landed_branch(repo, br): rec("already on main", name, br); continue
        if br in landtxt: rec("in a queued landing job", name, br); continue
        if newest[k][1] != br: rec("older attempt, newer exists", name, br, newest[k][1]); continue
        if tid in states and states[tid] != "ok": rec("job never finished ok", name, br, states[tid]); continue
        fam, base = CHAIN.sub("", tid), env.land_ready.base_of(repo)
        wt = env.ROOT / "work" / tid
        wbr = _wt_branch(wt) if wt.is_dir() else None
        on_wt = wt.is_dir() and (wbr if wbr is not None else env.git(str(wt), "rev-parse", "--abbrev-ref", "HEAD")) == br
        path, head = (str(wt), "HEAD") if on_wt else (str(repo), br)
        taken = lambda r: any((env.ROOT / d / f"{r}.md").exists() for d in ("queue", "taken", "done", "queue-merged", "queue-rejected"))   # a free id: not queued, running or finished anywhere
        again = next((r for n in itertools.count(1) if not taken(r := review_retry_id(fam, n))), "") if br in changed else ""
        if again and env.swarm_run.review_patch_seen(tid, repo, br): rec("same patch already reviewed", name, br); continue
        if again and (env.land_ready.standing(repo, base, br, fam, env.ROOT)[0] or len(env.land_ready.reviewed_as_is(repo, base, br, fam, env.ROOT)[0]) > 1): rec("reviewed as it is now, no land", name, br); continue   # one answer per state of the branch; a review without one is asked once more
        if again and any(review_retry_tail(f.stem, fam) for d in ("queue", "taken", "queue-merged", "queue-parked") for f in (env.ROOT / d).glob("rv-*.md") if d in ("queue", "taken") or f.stem == again): rec("review already queued or run", name, br); continue
        if not again and (env.swarm_run.review_exists(tid, repo, br) or (fam != tid and env.swarm_run.review_exists(fam, repo, br)) \
                or any((env.ROOT / d / n).exists() for d in ("queue", "taken", "done", "queue-merged", "queue-parked") for pre in ("rv", "rv2") for n in (f"{pre}-{fam}.md", f"{fit_id(pre+'-', fam)}.md")
                        if d in ("queue", "taken", "queue-merged") or env.land_ready.verdict(pre, fam, env.ROOT) != "none")):
            rec("review already queued or run", name, br); continue
        rid = again or fit_id("rv-", fam)
        _cwd = str(env.ROOT / "work" / rid) if not on_wt else str(env.ROOT / "work" / tid)
        collision = getattr(env, "review_id_collision", None)
        if collision and collision(env.ROOT, rid, _cwd, repo):
            rec("review id collides across repos", name, br); continue
        mb = env.git(repo, "merge-base", base, br)
        if not mb or not env.swarm_run.reviewable_diff(path, mb, head, fam): rec("no code to review", name, br); continue
        todo.append((rid, name, br, repo, on_wt, tid, fam, mb, base, env._gr(repo, "merge-tree", "--write-tree", base, br)[0] != 0))
    todo.sort(key=lambda t: not t[0].startswith("rv2-"))
    for i, (rid, name, br, repo, on_wt, tid, fam, mb, base, conflict) in enumerate(todo):
        if i >= env.UNREVIEWED_PER_RUN: deferred.append([name, br]); continue
        rec("to review" + (" (conflicts with main)" if conflict else ""), name, br)
        if dry or (env.ROOT / "queue" / f"{rid}.md").exists(): continue
        if rid.startswith("rv2-"):
            path = str(env.ROOT / "work" / tid) if on_wt else str(env.ROOT / "work" / rid)
            if env.swarm_run.queue_review(fam, path, br, mb, "", repo): queued_rv.append(rid)
            else: rec("could not queue review", name, br)
            continue
        tip = env.git(repo, "rev-parse", br)
        orig = next((str(env.ROOT / d / f"{stem}.md") for stem in dict.fromkeys((tid, fam)) for d in ("done", "taken", "queue", "queue-merged")
                     if (env.ROOT / d / f"{stem}.md").exists()), "")
        ctx = (f"Task this branch was built for: {orig}\n" if orig else "No saved task brief; take intent from the commit messages.\n")
        ctx += (f"Branch {br}; main here is {base}. " + ("It CONFLICTS with main: name the files and whether the work is still wanted. " if conflict else "")
                + "Also say if main already has the same change another way, or if merging would remove or revert work already on main. "
                  "Review only: do not merge, drop or delete anything.\n")
        cwd = str(env.ROOT / "work" / rid) if not on_wt else str(env.ROOT / "work" / tid)   # gone worktree: the runner checks the commit out from repo
        if env.add_brief(rid, f"cwd: {cwd}\nlane: any\npri: 6\nrepo: {repo}\ncommit: {tip}\n"
                          f"Independent review of commits {mb[:10]}..HEAD in this repo. {env.sr.requirements_flag(repo, mb, tip)}"
                          + env.sr.RV_ASK + ctx):
            queued_rv.append(rid)
        else: rec("could not queue review", name, br)
    seen, made = env._groom_mains(st, landing, dry, now)
    for key in ("older attempt, newer exists", "job never finished ok"):
        vals = out.get(key) or []
        if not vals: continue
        one = (lambda r: f"{r[0]}:{r[1]} -> {r[2]}") if key.startswith("older") else (lambda r: f"{r[0]}:{r[1]} ({r[2]})")
        env.flag(st, f"groom_unreviewed: {len(vals)} {key} (record a close or queue a redo): " + ", ".join(one(r) for r in vals[:40])
             + (f" (+{len(vals) - 40} more)" if len(vals) > 40 else "") + " [see GROOM_UNREVIEWED.json]")
    out["main drift"], out["deferred (review cap)"] = seen, deferred
    if not dry: env.put("GROOM_UNREVIEWED.json", json.dumps(out, indent=0, sort_keys=True))
    counts = {k: len(v) for k, v in out.items() if v and k not in ("main drift", "deferred (review cap)")}
    rv_n = len(queued_rv) if not dry else min(len(todo), env.UNREVIEWED_PER_RUN)
    summary = [f"rv {rv_n}" + (f" ({len(deferred)} over cap)" if deferred else "")]
    summary += [f"{k} {v}" for k, v in counts.items() if k not in ("to review", "to review (conflicts with main)")]
    if made: summary.append(f"reconcile {len(made)}")
    return "groom_unreviewed: " + ("; ".join(summary) or "nothing") + (f"; main {len(seen)}" if seen else "")

def landing(st, now=None, *, env):
    now = time.time() if now is None else now
    if env.DRY or (env.ROOT / "DRAIN").exists() or now - st.get("landing_at", 0) < env.LANDING_INTERVAL_S: return ""
    line, slow = env.land_share.run(env.ROOT, now, add=env.add_brief)
    env.put("LAND_DEGRADED.json", json.dumps(slow)); st["landing_at"] = now
    return line

def no_change_streaks(rows, *, env):
    """Build briefs whose last 3 ok runs committed nothing."""
    hist = {}
    for r in rows:
        if len(r) > 4 and r[3] == "ok" and r[4] != "no-repo" and not r[4].startswith("no branch") and not r[2].startswith(("rv", "hunt-", "sec-", "split-")):
            hist.setdefault(re.sub(r"(-cont|-retry|-rq|-r\d+)+$", "", r[2]), []).append(r[4] == "no-change" or r[4].startswith("commits=0"))
    return sorted(k for k, v in hist.items() if len(v) >= 3 and all(v[-3:]))

def deploy_companion(*, env):
    """Run ops.companion_install in a fresh checkout of the companion repo's origin/main, on every pass, so it must be safe to repeat. Its output is logged; exit 1 is reported."""
    name, install = _settings.get("ops.companion_repo"), _settings.get("ops.companion_install")
    if not name or not install: return []
    if env.DRY: return []
    repo = env.WS / name
    env.git(repo, "fetch", "-q", "origin")
    with tempfile.TemporaryDirectory() as d:
        tree = f"{d}/main"
        if env.run("git", "-C", str(repo), "worktree", "add", "-q", "--detach", tree, "origin/main")[0]: return [f"{name}: cannot check out origin/main"]
        try:
            rc, out = env.run(*map(os.path.expanduser, install), cwd=tree)
            if rc: return [f"{name} install failed: {out[-200:]}"]
            env.git(repo, "update-ref", "refs/swarm-live/companion", env.git(tree, "rev-parse", "HEAD").strip())   # done_gaps reads it
            if out: env.log_line("deploy", f"{name}: {out[-200:]}")
            return []
        finally: env.run("git", "-C", str(repo), "worktree", "remove", "--force", tree)

def landing_batch_hold(root):
    """The active landhost batch of this swarm checkout, so one batch's per-merge deploys lead to one restart after it."""
    me = os.path.realpath(root)
    for p in (p for pat in ("landhost-*.md", "land-*.md") for p in (root / "taken").glob(pat)):
        try: cwd = _brief.parse_headers(p.read_text(errors="replace"))[0].get("cwd", "")
        except Exception: continue
        if cwd and os.path.realpath(os.path.expanduser(cwd)) == me: return f"{p.stem} is landing this repo"
    return ""

def drift_skip(*, env):
    """Why auto-restart must wait: a job under 2 min old or nearly at its limit, or this repo's landing batch still running."""
    rows = {}
    for f in env.sr.raw_cells(env.status_file(env.ROOT)):
        if len(f) > 3 and f[3] == "start" and re.fullmatch(r"\d\d:\d\dZ", f[0] or ""): rows[f[2]] = f
    try: R = env.sw.load()
    except SystemExit as e: return [f"routing unreadable: {str(e)[:120]}"]
    lim, now, cur = {k: v.get("time_limit_s") for k, v in R["lanes"].items()}, time.time(), time.gmtime()
    curmin, why = cur.tm_hour * 60 + cur.tm_min, []
    for p in (env.ROOT / "taken").glob("*.md"):
        f = rows.get(p.stem); lane = f[1] if f else "-"; limit = lim.get(lane)
        try: age = now - float((env.ROOT / "live" / f"{p.stem}.start").read_text())
        except (OSError, ValueError):
            if not f: continue
            age = (curmin - (int(f[0][:2]) * 60 + int(f[0][3:5]))) % 1440 * 60 + 30
        if age < 120: why.append(f"{p.stem} ran {int(age)}s")
        elif limit and 0 <= limit - age <= 120: why.append(f"{p.stem} nearly done ({int(limit - age)}s left)")
    if batch := landing_batch_hold(env.ROOT): why.append(batch)
    return why

def drift_swarm(st, *, env):
    skip, dirty, service = {"DUE.tsv", "FEEDBACK.tsv"}, [], _settings.get("ops.service_unit")
    for line in env.git(env.ROOT, "status", "--porcelain").splitlines():
        parts = line.split(None, 1)
        if len(parts) < 2: continue
        path = parts[1].strip().strip('"')
        if " -> " in path: path = path.split(" -> ", 1)[1].strip().strip('"')
        if path not in skip: dirty.append(path)
    out = [f"swarm checkout has uncommitted code: {' '.join(dirty)[:200]}"] if dirty else []
    up = env.run("systemctl", "--user", "show", service, "-p", "ActiveEnterTimestamp", "--value")[1]; rc, epoch = env.run("date", "-d", up, "+%s")
    live = env.deploy.running(env.ROOT)   # a runner started from a release follows `swarm deploy`; one started from the checkout follows its HEAD
    target = live and env.deploy.current(env.ROOT) or "HEAD"
    start = live or (env.git(env.ROOT, "rev-list", "-1", "--first-parent", f"--before=@{int(epoch) + 1}", "HEAD").strip() if rc == 0 and up and epoch.strip().isdigit() else "")
    if start and not env.DRY and env.run("systemctl", "--user", "is-active", service)[0] == 0:
        env.git(env.ROOT, "update-ref", "refs/swarm-live/swarm", start)   # the code the running service started on
    changed = env.git(env.ROOT, "diff", "--name-only", f"{start}..{target}").split() if start else []
    code = sorted({p for p in changed if not NOT_CODE.search(p)})
    if changed and not code: env.log_line("deploy", "deploy skipped: tests/docs only")
    if not code: st.pop("restart_deferred", None)
    else:
        why, waited = env.drift_skip(), st.get("restart_deferred", 0)
        if why and waited < env.RESTART_DEFERRALS:
            st["restart_deferred"] = waited + 1
            return env.log_line("deploy", f"swarm restart deferred {waited + 1}/{env.RESTART_DEFERRALS}: {', '.join(why)}") or out
        st.pop("restart_deferred", None)
        try: lim = env.sw.drain_limit()
        except SystemExit: lim = 600
        rc, text = (0, "dry") if env.DRY else env.run(str(env.tool("swarm", env.ROOT)), "restart", timeout=lim + 300)
        env.log_line("deploy", f"swarm restart for {', '.join(code)}: rc={rc} {text[-160:]}")
    return out

def verify(st, *, env):
    drift = env.deploy_companion() + env.drift_swarm(st)
    flat = env.no_change_streaks(env.sr.raw_cells(env.status_file(env.ROOT))[-3000:])
    for d in drift: env.flag(st, "drift: " + d)
    if drift and drift != st.get("drift"): env.post(st, _config.site("launcher"), "ops-loop drift, redeploy or explain: " + "; ".join(drift))
    if set(flat) - set(st.get("flat", [])): env.post(st, _config.site("coordinator"), f"ops-loop: build briefs ok 3x with no commit: {', '.join(flat)}")
    st["drift"], st["flat"] = drift, flat
    return ("; ".join(drift) or "no drift") + (f"; no-commit x3: {', '.join(flat)}" if flat else "")

def newest(d, *, env):
    """Newest file mtime under d; os.walk does not follow symlinks."""
    best = 0.0
    for r, ds, fs in os.walk(d):
        ds[:] = [x for x in ds if x not in env.REGEN]
        for f in fs:
            try: best = max(best, os.lstat(os.path.join(r, f)).st_mtime)
            except OSError: pass
    return best

def _gather_base(r0, briefs, *, env):
    cwds, cmds, procs = [], [], []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try: cwds += [os.path.realpath(os.readlink(f"/proc/{pid}/{k}")) for k in ("cwd", "exe")]
        except OSError: pass
        try:
            toks = [t for t in pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0") if t]
            cmds.append(" ".join(toks)); procs.append(toks)
        except OSError: pass
    now, ago, back, prev, nowep = time.gmtime(), {}, 0, None, time.time()
    for f in reversed(env.sr.raw_cells(env.status_file(r0))):
        if len(f) > 2:
            ep, md, _ = env.sr.row_stamp(f)
            md = md if ep is None else int(ep % 86400 // 60)
            if ep is not None: back = (nowep - ep) / 60.0
            elif md is not None:
                back = (now.tm_hour * 60 + now.tm_min - md) % 1440 if prev is None else back + (prev - md) % 1440
                prev = md
            if ep is not None or md is not None:
                ago.setdefault(f[2], back)
                prev = int(ep % 86400 // 60) if ep is not None else md
    return {"stems": [f.stem for f in briefs], "texts": [env.read(f) for f in briefs], "cwds": cwds, "cmds": cmds, "procs": procs, "ago": ago,
            "landed": set(env.read(env.landed_file(r0)).split()),
            "ready": {x for l in env.read(env.land_ready_file(r0)).splitlines() for x in l.split() if x.startswith("lane/")}}

def gather(root=None, *, env, read_briefs=True):
    """What tidy reads outside a worktree. root defaults to ROOT. read_briefs=False: the caller reads the briefs it needs itself."""
    r0 = pathlib.Path(root) if root is not None else env.ROOT
    briefs = [f for q in [*r0.glob("queue*"), r0 / "taken"] for f in (q.glob("*.md") if q.is_dir() else [q] if q.is_file() else [])] if read_briefs else []
    return env._gather_base(r0, briefs)

def gather_live(root=None, *, env):
    """gather() with live briefs only: queue, taken and runnable parked queues (never queue-merged/rejected or paused)."""
    r0 = pathlib.Path(root) if root is not None else env.ROOT
    dirs = [r0 / "queue", r0 / "taken"]
    try: kids = list(r0.iterdir())
    except OSError: kids = []
    dirs += [d for d in kids if d.is_dir() and not d.is_symlink() and (d.name == "queue-parked" or d.name == "parked" or d.name.startswith("parked-"))]
    briefs = [f for q in dirs if q.is_dir() for f in sorted(q.glob("*.md")) if f.is_file() and not f.is_symlink()]
    return env._gather_base(r0, briefs)

def reflog_tips(repo, d, *, env):
    """Tips of commits only d's HEAD reflog reaches; [] if none, None if git fails."""
    shas = (env.gq(d, "log", "-g", "--format=%H", "HEAD") or "").split()
    if not shas: return []
    r = subprocess.run(["git", "-C", repo, "rev-list", "--stdin", "--not", "--branches", "--tags", "--remotes"], input="\n".join(shas) + "\n", capture_output=True, text=True)
    only = r.stdout.split() if r.returncode == 0 else None
    if not only: return only
    m = subprocess.run(["git", "-C", repo, "merge-base", "--independent", *only], capture_output=True, text=True)
    return m.stdout.split() if m.returncode == 0 else None

def pin_tidy(repo, name, sha, *, env):
    """Keep sha at refs/swarm-pin/<name> (never overwrite another sha); False on failure."""
    if not sha: return False
    ref = f"refs/swarm-pin/{name}"
    cur = (env.gq(repo, "rev-parse", "--verify", "-q", ref) or "").strip()
    if cur == sha: return True
    if cur:
        for i in range(2, 100):
            r2 = f"{ref}-{i}"   # not <name>/<i>: git cannot hold both x and x/2
            c2 = (env.gq(repo, "rev-parse", "--verify", "-q", r2) or "").strip()
            if c2 == sha: return True
            if not c2: ref = r2; break
        else: return False
    return env.run("git", "-C", repo, "update-ref", ref, sha)[0] == 0

def pin_dirty(repo, name, d, *, env):
    """Pin the working tree and staged index at refs/swarm-pin/<name> without touching the worktree."""
    gitdir, lost = (env.gq(d, "rev-parse", "--absolute-git-dir") or "").strip(), []
    for r, ds, fs in os.walk(d, onerror=lost.append):
        if r != str(d) and ".git" in ds + fs: lost.append(r)
    if lost or not gitdir or os.path.isdir(os.path.join(gitdir, "modules")): return ""
    with tempfile.TemporaryDirectory() as t:
        at = f"@{(env.gq(d, 'log', '-1', '--format=%ct') or '0').strip()} +0000"   # fixed dates: the same tree gives the same pin
        senv = {**os.environ, "GIT_INDEX_FILE": os.path.join(t, "index"), "GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at}
        def g(*a, inp=""):
            from swarm.core.landing import state as landing_state
            r = landing_state.git_proc(d, *a, config=("user.name=swarm", "user.email=swarm@localhost"), text=True, errors="surrogateescape", input=inp, env=senv, unavailable=subprocess.CompletedProcess(a, 124, "", "git unavailable"))
            return r.stdout.strip() if r.returncode == 0 else None
        commit = lambda tree, *parents: tree and g("commit-tree", tree, *(x for p in parents for x in ("-p", p)), "-m", f"tidy: working tree of {name}")
        try: shutil.copy2(os.path.join(gitdir, "index"), os.path.join(t, "index"))
        except OSError: return ""
        staged = commit(g("write-tree"), "HEAD")
        if not staged or g("read-tree", "HEAD") is None: return ""
        links = [g("ls-tree", "-r", c) for c in (staged, "HEAD")]
        if None in links or any(x.startswith("160000") for t in links for x in t.splitlines()): return ""   # git does not look inside a submodule dir
        files, new = g("ls-files", "-z", "--cached", "--others", "--exclude-standard"), g("ls-files", "-z", "--others", "--exclude-standard")
        attrs = g("check-attr", "-z", "--stdin", "filter", inp=files or "")
        if None in (files, new, attrs) or set(attrs.split("\0")[2::3]) - {"unspecified", "unset"}: return ""
        if sum(os.lstat(p).st_size for x in new.split("\0") if x and os.path.lexists(p := os.path.join(str(d), x))) > env.ARCHIVE_MAX: return ""
        if g("add", "-A") is None: return ""
        sha = commit(g("write-tree"), "HEAD", staged)
        same = g("diff", "--quiet") is not None and g("ls-files", "--others", "--exclude-standard") == ""
        if not sha or not same or not env.pin_tidy(repo, name, sha): return ""
        return sha if env.gq(repo, "for-each-ref", "--points-at", sha, "refs/swarm-pin/") else ""

def archive_ignored(name, d, ignored, *, env):
    """Copy small ignored non-regenerable paths to work-archive/<name>/ before removal."""
    if not ignored: return True
    dst_root = env.ROOT / "work-archive" / name
    for e in ignored:
        src = os.path.join(str(d), *e.split("/"))
        try:
            if os.path.islink(src): sz = os.lstat(src).st_size
            elif os.path.isdir(src): sz = env.du(src)
            elif os.path.exists(src): sz = os.lstat(src).st_size
            else: continue
        except OSError: continue
        if sz > env.ARCHIVE_MAX: continue
        dst = dst_root / e
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if os.path.islink(src):
                if dst.is_symlink() or dst.exists(): dst.unlink()
                os.symlink(os.readlink(src), dst)
            elif os.path.isdir(src): shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
            else: shutil.copy2(src, dst)
        except OSError: return False
    return True


def _landed_info(tid, cells, *, env):
    state, got = cells[3], (cells[4] if len(cells) > 4 else "")
    if state == "ok": verdict = "no-change" if got.startswith("no-change") else "ok"
    elif state == "no-change": verdict = "no-change"
    elif state in ("noop", "no_work"): verdict = "noop"
    elif state == "stuck": verdict = "stuck"
    elif state == "dropped":   # a close still tells the asker, unless a later attempt carries the work
        if env._has_successor(tid): return None
        verdict = "dropped"
    elif state.startswith("fail") or state == "reviewed": verdict = state
    elif state == "stopped":
        if "cont queued" in " ".join(cells[4:]) or (env.ROOT / "queue" / f"{fit_id('', tid, '-cont')}.md").exists(): return None
        verdict = "stopped"
    else: return None
    cm, sm = re.search(r"commits=(\S+)", got), re.search(r"sha=(\S+)", got)
    commits, sha = (cm[1] if cm else ""), (sm[1] if sm else "")
    detail = " ".join(x for x in (f"commits={commits}" if commits else "", f"sha={sha}" if sha else "") if x) or got or "-"
    nobr = state == "dropped" or "no branch" in " ".join(cells[4:])
    log = cells[6] if len(cells) > 6 and cells[6] not in ("", "-") else ""
    return {"id": tid, "lane": cells[1], "verdict": verdict, "commits": commits, "sha": sha,
            "detail": detail, "branch": "" if nobr else f"lane/{tid}-swarm", "log": log}

def landed_notify(st, *, env):
    """Batch new final watched briefs into one bus post per tick; mark seen after success."""
    f = env.ROOT / "notify.json"; cfg = env.jload(f, {})
    watches = cfg.get("watch", []) if isinstance(cfg, dict) else []
    seen = cfg.setdefault("seen", {}) if isinstance(cfg, dict) else {}
    if not watches: return "no watches"
    latest = {}
    for c in env.sr.raw_cells(env.status_file(env.ROOT)):
        if len(c) > 3 and c[2] != "-": latest[c[2]] = c
    groups, batch = {}, []
    for w in watches:
        prefix, to, sender = w.get("prefix", ""), _config.successor(w.get("to") or _config.site("status")), w.get("sender", "swarm")
        if not prefix: continue
        for tid, cells in latest.items():
            if not tid.startswith(prefix) or tid in seen or tid in batch: continue
            if info := env._landed_info(tid, cells):
                dp = getattr(env, "done_push", None)
                who = dp and dp.asker_of(tid, dp._base(tid))
                if who and not tid.startswith(("rv-", "rv2-", "rvb-")) and env.recipient.mailbox_of(who) == env.recipient.mailbox_of(to):   # the completion push already tells this asker
                    seen[tid] = {**info, "at": time.time()}; continue
                batch.append(tid); groups.setdefault((to, sender), []).append(info)
    if not batch: env.jsave(f, cfg); return "nothing new"
    if env.DRY: return f"dry: would post {len(batch)} landed brief(s): {', '.join(sorted(batch))}"
    posted = []
    for (to, sender), items in groups.items():
        ids = sorted(x["id"] for x in items)
        lines = [f"{len(ids)} swarm briefs landed:"]
        show = items[:19] if len(items) <= 19 else items[:18]
        lines += [f"{x['id']} {x['verdict']} {x['detail']} {x['lane']} {x['branch']}" for x in show]
        if len(items) > len(show): lines.append(f"... and {len(items) - len(show)} more")
        key = "swarm-landed-" + hashlib.sha1(",".join(ids).encode()).hexdigest()[:16]
        res = env.recipient.post_bus("\n".join(lines[:20]), key, to=env.recipient.resolve(to, "", to), sender=sender)
        ok = res.returncode == 0 if hasattr(res, "returncode") else bool(res)
        if not ok: continue
        seen.update({x["id"]: {**x, "at": time.time()} for x in items}); env.jsave(f, cfg); posted += ids
    if not posted: return f"post failed, will retry: {', '.join(sorted(batch))}"
    return f"posted {len(posted)} brief(s) to bus: {', '.join(sorted(posted))}"

def push(st, *, env):
    """Idempotent completion-push catch-up for finishes missed at job end."""
    if env.DRY:
        rows, seen = env.done_push.latest_rows(), set()
        f = env.done_push.seen_file()
        if f.exists():
            try: seen = set(json.loads(f.read_text()))
            except (OSError, ValueError): pass
        return f"dry: would push {len([t for t in rows if t not in seen])} finished job(s)"
    try: return env.done_push.completion_push(background=True)
    except FileNotFoundError: return "push duty: a brief file vanished mid-scan, skipped the rest (retries next tick)"

def status_now(st, *, env):
    """Write STATUS_NOW.json (RCA 12-23 sec 4): the same snapshot `swarm status --json` prints, cached every tick."""
    if env.DRY: return "dry: would write STATUS_NOW.json"
    env.put("STATUS_NOW.json", json.dumps(env.sr.snapshot(env.ROOT), indent=1) + "\n")
    return ""

def notify_once(st, cause, text, now=None, *, env):
    """Send text through site.notify_cmd, or to the log without one, unless this cause went out in the last 12 h. True when sent."""
    now = time.time() if now is None else now
    sent = st.setdefault("notified", {})
    if now - sent.get(cause, 0) < env.NOTIFY_GAP_S or env.DRY: return False
    cmd = _settings.alert_cmd("swarm", text)
    rc = env.run(*cmd, timeout=60)[0] if cmd else 0
    if not cmd: env.log_line("alert", text)
    if rc == 0: sent[cause] = now
    return rc == 0

def _missing_sessions(env, names):
    """The names site.session_cli does not list; none when the list cannot be read: only a real absence alerts."""
    cli = _settings.path("site.session_cli")
    if not names or not cli: return []
    try:
        rc, out = env.run(str(cli), "ls", "--json")
        have = {s.get("name") for s in json.loads(out)}
        return [n for n in names if n not in have] if rc == 0 else []
    except (OSError, ValueError, TypeError, AttributeError): return []

def watch_causes(st, now=None, *, env):
    """{cause: text} for what needs a human right now."""
    now, out = time.time() if now is None else now, {}
    rows = [r for r in env.sw.status_rows(2) if len(r) > 3]
    def msg(r):   # the status and message cells only: no job id, no paths (a patch=/x/fx-fail-402-stop.patch is not a 402)
        return " ".join(re.sub(r"\S*/\S*", " ", c.replace(r[2], " ") if r[2] not in ("", "-") else c) for c in r[3:])
    for lane in sorted({r[1] for r in rows if r[3].startswith(("fail", "quota")) and re.search(r"(?<!=)\b401\b|unauthori[sz]ed|invalid api key", msg(r), re.I)}):
        out[f"key401:{lane}"] = f"swarm: {lane} key fails 401 (STATUS last 2 h); renew the key"
    for lane in sorted({r[1] for r in rows if r[3].startswith(("fail", "quota")) and re.search(r"credit[_ ]depleted|insufficient (credit|balance)|(?<!=)\b402\b", msg(r), re.I)}):
        out[f"credits:{lane}"] = f"swarm: {lane} credits depleted (STATUS last 2 h); top up"
    # only failed calls alert: a provider's account page can say "depleted" while its calls succeed
    if not (env.ROOT / "STOP").exists():
        for unit in _settings.get("ops.units"):
            if env.paused() and "nudge" in unit: continue
            if env.run("systemctl", "--user", "is-active", unit)[1] != "active": out[f"unit:{unit}"] = f"swarm: {unit} is not active"
        for name in _missing_sessions(env, _settings.get("ops.watch_sessions")):
            out[f"session:{name}"] = f"swarm: session {name} is missing"
    q = bool(list((env.ROOT / "queue").glob("*.md")))
    if q or "queue_seen" not in st: st["queue_seen"] = now
    if not q and now - st["queue_seen"] > 12 * 3600: out["queue_empty"] = "swarm: queue empty for over 12 h"
    du = shutil.disk_usage(env.ROOT)
    if 100 * du.used > _settings.get("ops.disk_alarm_pct") * du.total: out["disk"] = f"swarm: disk {100 * du.used / du.total:.0f}% full (work/ is the usual weight; swarm tidy)"
    c = [r[3] for r in rows if r[2] != "-" and (r[3] == "ok" or r[3].startswith("fail")) and not re.search(r"rc=-(9|15)\b", r[3])]
    if len(c) >= 10 and c.count("ok") * 2 < len(c):
        st.setdefault("low_ok_since", now)
        if now - st["low_ok_since"] >= 2 * 3600 - 60: out["low_ok"] = f"swarm: whole-swarm ok {100 * c.count('ok') // len(c)}% over {len(c)} jobs for 2 h"
    else: st.pop("low_ok_since", None)
    if (env.ROOT / "PAID_STOP.json").exists():
        d = env.jload(env.ROOT / "PAID_STOP.json", {})
        if d.get("day") == time.strftime("%Y-%m-%d", time.gmtime(now)):
            lanes = d.get("lanes", []); promo = [l for l in lanes if l in d.get("promo_lanes", [])]; payg = [l for l in lanes if l not in promo]; parts = []
            if payg: parts.append(f"paid lanes stopped, ${d.get('total', 0):.2f} billed today over their daily_usd ({', '.join(payg)})")
            if promo: parts.append(f"promo lanes stopped, ${d.get('promo_total', 0):.2f} billed today over tick.promo_usd ${d.get('promo_limit')} ({', '.join(promo)})")
            if not parts: parts.append(f"paid lanes stopped ({', '.join(lanes)})")
            out["paid_stop"] = "swarm: " + "; ".join(parts)
    return out

def watch(st, *, env):
    """Quiet by default: returns "" (no log line) when nothing needs a human."""
    causes = env.watch_causes(st)
    sent = [c for c, t in causes.items() if env.notify_once(st, c, t)]
    return f"notified: {', '.join(sent)}" if sent else ""

def heartbeat(st, now=None, *, env):
    """Runs in tune(): page the operator (once per notify gap) when the tick has finished no duty for 90 min."""
    now = time.time() if now is None else now
    try: mins = int((now - (env.ROOT / "ops_state.json").stat().st_mtime) // 60)
    except OSError: return ""
    if mins < 90:
        st.get("notified", {}).pop("dead_tick", None)   # healthy again: the next stall pages at once
        return ""
    sent = env.notify_once(st, "dead_tick", f"swarm: the ops tick finished nothing for {mins} min; check the timer that runs swarm tick", now)
    return f"notified: tick dead {mins} min" if sent else ""

def brief_bounces(st, *, env):
    """Keep missing-output notices in audit when the job recovered or has a successor."""
    since = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(time.time() - 7 * 86400))
    try:
        con = env.tele().connect(ro=True)
        rows = con.execute("SELECT brief_id, submitter, cause, detail, MAX(ts), brief_head FROM failures WHERE blame='brief' AND brief_id!='' AND submitter!='rv' AND ts>=? GROUP BY brief_id ORDER BY MAX(ts) DESC LIMIT 500", (since,)).fetchall()   # one row per brief: repeated attempts cannot crowd out other briefs
        con.close()
    except Exception: return ""
    done, n = st.setdefault("bounced", {}), 0
    dp, latest = env.done_push, None
    for bid, sub, cause, detail, ts, head in rows:
        if bid in done: continue
        fix = env.brief_reason.fix(detail) or env.BRIEF_FIX.get(cause, "fix the brief (cwd, size for the lane, one runnable check, named output)")
        text = f"swarm brief {bid} bounced ({cause}): {detail or cause} -- fix: {fix}"
        missing = cause == "missing_output"
        if missing and latest is None: latest, pending = dp.latest_rows(), dp.pending_bases()
        handled = missing and (latest.get(bid, [])[3:4] == ["ok"] or dp.chain_alive(bid, latest, env.ROOT, dp._base, lambda: pending))
        repeat = (not handled) and _brief.repeat_bounce(env.ROOT, bid, cause)
        to = _config.site("audit") if (handled or repeat) else env.recipient.resolve(sub, dp.brief_text_of(bid) or head, sub or "unknown")
        if env.post(st, to, text, key=f"brief-{bid}"):
            done[bid] = ts; env.sw.brief_note("bounced", bid, text, root=env.ROOT); n += 1
    if len(done) > 500: st["bounced"] = dict(sorted(done.items(), key=lambda kv: kv[1] or "")[-500:])
    return f"bounced {n} brief(s)" if n else ""
