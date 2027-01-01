"""Admin verbs: caps, model, restart, drain/resume, config, init, doctor, run, fill, tick, notify and tidy."""

def service_age():
    """Seconds since the runner's service became active; endless when it is not running."""
    unit = _settings.get("ops.service_unit")
    us = sh("systemctl", "--user", "show", unit, "-p", "ActiveEnterTimestampMonotonic", "--value")
    active = sh("systemctl", "--user", "is-active", unit) == "active"
    return time.clock_gettime(time.CLOCK_MONOTONIC) - int(us) / 1e6 if active and us.isdigit() else float("inf")


def drain_limit():
    """Seconds a drain restart waits for running jobs to finish; schedule.drain_limit_s of the routing config, default 600."""
    from swarm.core import claim as _claim
    return _claim.drain_limit()


def restart_waits(since=None):
    """Taken jobs a restart would cut off: every job except a recorded box job the next runner adopts (Agent37 or SSH).
    With `since` (a drain's start), a job taken after it is not waited for: a box job still setting up only loses its
    setup when requeued, and one starting every cycle would otherwise hold the restart for ever. A job from before the
    drain with no adoptable record still holds it."""
    def cut(tid):
        if runner().box_record(tid): return False
        if since is not None:
            try: started = float((ROOT / "live" / f"{tid}.start").read_text())
            except (OSError, ValueError): started = None
            if started is not None and started >= since: return False
        return True
    return [f.stem for f in (ROOT / "taken").glob("*.md") if cut(f.stem)]


def drain_since():
    """When the wait a restart (or a manual drain) counts jobs from: the DRAIN file's mtime, else the quiet wait's start, else now."""
    try: return (ROOT / "DRAIN").stat().st_mtime
    except OSError: pass
    try: return float((ROOT / ".restart_since").read_text().strip())
    except (OSError, ValueError): pass
    try: return (ROOT / ".restart_pending").stat().st_mtime
    except OSError: return time.time()


PEND_TTL = 1800   # a pending restart flag expires this long after its waiting process wrote it


def pend_parse(pend):
    """(mode, pid, expiry) of the pending flag: now or plain, the waiting process's pid, its deadline."""
    try: text = pend.read_text()
    except OSError: return ("", None, None)
    lines = text.splitlines()
    mode = "now" if lines and lines[0].split() and lines[0].split()[0] == "now" else ""
    nums = re.findall(r"\d+(?:\.\d+)?", text)
    pid = int(float(nums[0])) if nums else None
    exp = float(nums[1]) if len(nums) > 1 else None
    return mode, pid, exp


def pid_alive(pid):
    """True when a pid still names a process."""
    try: return pid and pid > 1 and os.path.exists(f"/proc/{pid}")
    except OSError: return False


def pend_alive(pend):
    """A pending flag still guards its restart: the waiting process lives and its expiry has not passed.
    A flag without a pid keeps the old mtime freshness."""
    mode, pid, exp = pend_parse(pend)
    if pid: return pid_alive(pid) and (exp is None or time.time() < exp)
    try: return time.time() - pend.stat().st_mtime < 900
    except OSError: return False


def pend_dead(pend):
    """True when the pending flag is there but its restart no longer waits."""
    try: return pend.exists() and not pend_alive(pend)
    except OSError: return False


def overtaken():
    """A waiting restart is no longer wanted: `restart --now` came or already served it (pending file says now, or is gone), or `swarm resume` lifted it; a dead pending flag is ignored too."""
    pend = ROOT / ".restart_pending"
    if not pend.exists(): return True
    try: mode = pend_parse(pend)[0]
    except OSError: return True
    return mode == "now" or pend_dead(pend)


def drain_wait(limit=None):
    """A quiet wait (or a manual drain): wait up to the limit (default 10 min) for the jobs a restart would cut off; False means some still run."""
    lim = drain_limit() if limit is None else limit
    t0, since = time.time(), drain_since()
    while time.time() - t0 < lim:
        if overtaken(): break
        if not restart_waits(since): return True
        active = subprocess.run(["systemctl", "--user", "is-active", _settings.get("ops.service_unit")], capture_output=True, text=True).stdout.strip()
        if active != "active": break   # service down: nothing will finish the jobs
        time.sleep(10)
    return not restart_waits(since)


def restart_unit(kind):
    """Timer name for a deferred restart ("later") or its retry ("retry", a second name while the first unit still exists), from the service unit so two installs under one user never share one."""
    return f"{_settings.get('ops.service_unit').removesuffix('.service')}-restart-{kind}"


def restart_later(secs, unit):
    """Run `swarm restart` once in secs seconds as a transient timer; returns systemd's error, "" when scheduled."""
    at = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(time.time() + secs))   # a clock time: every daemon-reload starts an --on-active countdown again, so it kept slipping (12-22)
    keep = [f"--setenv={k}={os.environ[k]}" for k in ("SWARM_ROUTING", "CRSS_HOME") if os.environ.get(k)]
    r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--on-calendar={at}", "--timer-property=AccuracySec=1s",
                        f"--unit={unit}", "--setenv=SWARM_RESTART_FOREGROUND=1", *keep, str(tool("swarm", ROOT)), "restart"], capture_output=True, text=True)
    return "" if r.returncode == 0 else r.stderr.strip() or f"systemd-run exit {r.returncode}"


def restart_timers_stop():
    for kind in ("later", "retry"): subprocess.run(["systemctl", "--user", "stop", f"{restart_unit(kind)}.timer"], capture_output=True)


def restart(a):
    """One graceful restart, coalesced. Plain call returns at once: a detached waiter writes the pending flag, waits for running jobs (drain_limit, default 10 min) while an existing DRAIN holds new host starts, and restarts with WIP saved; --now keeps the old synchronous kill-and-requeue restart."""
    if a.no_restart: print(f"{_config.ROUTING_NAME} saved; takes effect at the next graceful restart (batch edits, then `swarm restart`)"); return
    pend = ROOT / ".restart_pending"   # coalesce: every request touches this; the first caller waits for 30 s of quiet, then ONE restart serves all edits saved before it
    now = getattr(a, "now", False)
    bg = os.environ.get("SWARM_RESTART_BG") == "1"
    if bg:
        pend.write_text(f"\n{os.getpid()} {int(time.time() + PEND_TTL)}\n")
    else:
        mode, pid, exp = pend_parse(pend) if pend.exists() else ("", None, None)
        pending = pend.exists() and pend_alive(pend)
        if pending and (not now or mode == "now"): pend.touch(); print("a restart is already pending; your edits go live with it"); return
        if not now and os.environ.get("SWARM_RESTART_FOREGROUND") != "1":
            child = subprocess.Popen([str(tool("swarm", ROOT)), "restart"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True, env={**os.environ, "SWARM_RESTART_BG": "1"})
            pend.write_text(f"\n{child.pid} {int(time.time() + PEND_TTL)}\n")
            print("restart waiting in the background: it waits for running jobs to finish, then restarts (swarm status shows it)")
            return
        pend.write_text(("now\n" if now else "\n") + f"{os.getpid()} {int(time.time() + PEND_TTL)}\n")
    try:
        while time.time() - pend.stat().st_mtime < 30: time.sleep(5)
    except FileNotFoundError: print("another restart just served this one"); return
    wait = int(max(0, _settings.get("schedule.restart_min_gap_s") - service_age()))
    if wait > 0 and not getattr(a, "now", False):
        err = restart_later(wait, restart_unit("later"))   # the deferred restart waits quietly when it fires
        pend.unlink(missing_ok=True); (ROOT / ".restart_since").unlink(missing_ok=True)
        if err and "already" not in err: print("could not schedule the restart:", err[:200], "(--now to force)")
        else: print(f"restart scheduled in {wait // 60} min" if not err else "a restart is already scheduled; your edits go live with it", "(--now to force)")
        return
    manual_drain = (ROOT / "DRAIN").exists() and (ROOT / "DRAIN").read_text(errors="replace").strip() != "restart"
    wrote_drain = False
    if getattr(a, "now", False):
        drained = True   # --now keeps the current behaviour: restart at once, jobs are saved and requeued
    else:
        (ROOT / ".restart_since").write_text(f"{time.time()}\n")
        if not manual_drain and not (ROOT / "DRAIN").exists():
            (ROOT / "DRAIN").write_text("restart\n"); wrote_drain = True   # hold new host starts while running jobs finish, so the restart cuts nothing young
            _release.sync_hold(ROOT)
        drained = drain_wait()
        if overtaken():
            if pend.exists() and pend_parse(pend)[0] != "now": pend.unlink(missing_ok=True)
            (ROOT / ".restart_since").unlink(missing_ok=True)
            if wrote_drain: (ROOT / "DRAIN").unlink(missing_ok=True); _release.sync_hold(ROOT)
            print("another restart served this one, or `swarm resume` called it off; standing down"); return
        if not drained:
            left = len(restart_waits(drain_since()))
            manual_drain = (ROOT / "DRAIN").exists() and (ROOT / "DRAIN").read_text(errors="replace").strip() != "restart"   # reread: the operator may have set it while we waited
            if manual_drain:
                restart_timers_stop()
                err = restart_later(60, restart_unit("later")) and restart_later(60, restart_unit("retry"))
                pend.unlink(missing_ok=True)
                print(f"{left} host job(s) still running; graceful restart deferred under a manual drain, DRAIN kept" + (f" (retry not scheduled: {err[:160]})" if err else ""))
                return   # an operator's manual drain is never lifted and never forced past it
            print(f"{left} host job(s) still running past the drain limit; restarting with WIP saved and leftovers requeued")
        else:
            print("drained")
    manual_drain = (ROOT / "DRAIN").exists() and (ROOT / "DRAIN").read_text(errors="replace").strip() != "restart"   # reread before the restart lands
    restart_timers_stop()   # this restart serves it; a later one would kill jobs again
    subprocess.run(["systemctl", "--user", "restart", _settings.get("ops.service_unit")])
    if not manual_drain:
        (ROOT / "DRAIN").unlink(missing_ok=True)   # the new service takes briefs again at once; a manual `swarm drain` stays
        _release.sync_hold(ROOT)
    (ROOT / ".restart_since").unlink(missing_ok=True)
    pend.unlink(missing_ok=True)   # last: a restart still waiting reads either file and stands down
    print("swarm restarted (WIP saved, leftovers requeued, boxes adopted)")


def fill_bucket(now=None, hungry=True):
    """Fill round bucket in one format t<MMDD><HH>; non-hungry rounds the hour down to a 10-hour block."""
    t = time.gmtime(now)
    hour = t.tm_hour if hungry else (t.tm_hour // 10) * 10
    return f"t{t.tm_mon:02d}{t.tm_mday:02d}{hour:02d}"


def tick_state():
    """tick.json state: the tick's own memory (stuck count, round). A corrupt or half-written file is logged and read as {}."""
    f = ROOT / "tick.json"
    try: st = json.loads(f.read_text()) if f.exists() else None
    except (OSError, ValueError) as e:
        print(f"tick.json corrupt ({e}); using {{}}", file=sys.stderr); st = None
    return st if isinstance(st, dict) else {"stuck": 0, "round": ""}


def notify_load():
    d = _landing_state.json_read(ROOT / "notify.json", {})
    return {**{"watch": [], "seen": {}}, **(d if isinstance(d, dict) else {})}


def notify_save(d):
    _landing_state.json_write(ROOT / "notify.json", d)


def save_routing(mut):
    """Edit the config atomically through _config.save_routing (lock, validation, backup); reloads within 10 s: no restart."""
    return _config.save_routing(mut, ROUTING)


def cmd_caps(a):
    as_json = bool(getattr(a, "json", False))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _allocator.set_caps(ROOT, load(), a.pairs, save_routing)
    if as_json:
        L = load()["lanes"]
        caps = {k: L[k]["cap"] for k in L} if not a.pairs else dict(x.partition("=")[::2] for x in a.pairs)
        print(json.dumps({"state": "ok", "caps": caps}))
    else:
        print(buf.getvalue(), end="")


def cmd_model(a):
    k, _, m = a.pair.partition("="); L = load()["lanes"]
    if k not in L: _fail(f"model: unknown lane {k!r} (lanes: {', '.join(sorted(L))})")
    if not m: _fail(f"model: {k}= needs a model name")
    valid = sorted(L[k].get("trailer_by_model", {}))   # a lane that names its models takes only those
    if valid and m not in valid: _fail(f"model: only {k}=<{'|'.join(valid)}> (lanes: {', '.join(n for n, v in L.items() if v.get('trailer_by_model'))})", 2)
    save_routing(lambda r: r["lanes"][k].__setitem__("model", m))
    if getattr(a, "json", False): print(json.dumps({"state": "ok", "lane": k, "model": m}))
    else: print(f"{k} model {m} (applies within 10 s, no restart)")


MANUAL_DRAIN_S = 4 * 3600


def cmd_restart(a):
    a.no_restart = False
    if not getattr(a, "json", False): restart(a); return
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf): restart(a)
    msg = buf.getvalue().strip()
    state = "soaked" if "takes effect at the next" in msg else "pending" if "already pending" in msg else "scheduled" if "scheduled" in msg else "restarted"
    print(json.dumps({"state": state, "message": msg}))


def cmd_nudge(a):
    as_json = bool(getattr(a, "json", False))
    tid = getattr(a, "id", None)
    if not shutil.which(nudge.CRSS): _fail("nudge: " + needs.session_missing(nudge.CRSS), 2)
    if not tid:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf): sent = nudge.main() or 0
        if as_json: print(json.dumps({"state": "ok", "action": "nudge", "sent": sent}))
        else: print(f"nudge: {sent} sent")
        return
    text = _txt(a)
    if not text: _fail("nudge: ID then TEXT (a follow-up to a running or finished job, sent to its submitter)", 2)
    dp = recipient; base = _history.CHAIN_RE.sub("", tid)
    sub = _config.successor(dp.submitter_of(tid, base, dp.brief_text_of(tid) or dp.brief_text_of(base)))
    if not sub or sub in ("rv", "unknown", "-"): _fail(f"nudge: no submitter mailbox recorded for {tid}", 2)
    r = recipient.run_notice([nudge.CRSS, "send", sub, f"swarm follow-up on job {tid} (branch lane/{base}-swarm): {text}"], strict=True, capture_output=True, text=True)
    if r.returncode != 0: _fail(f"nudge refused by the session tool (rc={r.returncode}): {(r.stdout + r.stderr).strip()[:200]}", 2)
    if as_json: print(json.dumps({"state": "sent", "id": tid, "to": sub}))
    else: print(f"nudge {sub}: follow-up sent on {tid}")


def cmd_flag(a):
    f = ROOT / "DRAIN"
    f.write_text("manual\n") if a.cmd == "drain" else f.unlink(missing_ok=True)
    if a.cmd != "drain":   # resume lifts a manual drain and calls off a waiting restart alike
        (ROOT / ".restart_pending").unlink(missing_ok=True); (ROOT / ".restart_since").unlink(missing_ok=True)
    _release.sync_hold(ROOT)
    print(f"drain on: no new starts, running jobs finish; ends with `swarm resume`, or by itself after {MANUAL_DRAIN_S // 3600} h" if a.cmd == "drain" else "drain off")


def cmd_config(a):
    """List every setting with its value and meaning, or check the file."""
    cfg = json.loads(_config.active_path().read_text()) if _config.active_path().exists() else {}
    if a.reference: print(_settings.reference()); return
    if a.check:
        bad = (_config.validate(cfg) if cfg else [f"no config at {_config.active_path()}; copy examples/routing.example.json there"]) + _settings.problems(cfg)
        print("\n".join(bad) or "config ok"); sys.exit(1 if bad else 0)
    rows = [r for r in _settings.rows(cfg) if a.prefix in r[0]]
    if a.json: print(json.dumps([{"key": k, "value": v, "default": d, "meaning": why} for k, v, d, why in rows], indent=1)); return
    print(f"config: {_config.active_path()}")
    for k, v, d, why in rows: print(f"{k} = {json.dumps(d if v is None else v)}{' (default)' if v is None else ''}\n    {why}")


def _init_key_missing(label, ref, missing):
    ref = str(ref or "").strip()
    if not ref: return
    if ref.startswith(("env:", "file:")):
        from swarm.core import secrets
        ok = secrets.get(ref) is not None
    else:
        p = pathlib.Path(os.path.expanduser(ref))
        try: ok = p.is_file() and bool(p.read_text(errors="replace").strip())
        except OSError: ok = False
    if not ok: missing.append(f"key missing: {label} ({ref})")


def cmd_init(_a=None):
    """Set up a new install here: config from the example when missing (never overwritten), the state dirs,
    then print what is still missing (programs, keys, systemd) and the next command to run."""
    cfg_path = _config.active_path()
    example = CODE / "examples/routing.example.json"
    if cfg_path.exists():
        print(f"config: kept {cfg_path} (already exists)")
    else:
        text = example.read_text()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(cfg_path, "x") as f: f.write(text)
            print(f"config: created {cfg_path} from {example}")
        except FileExistsError:
            print(f"config: kept {cfg_path} (already exists)")
    for name, had, d in _queue.ensure_dirs(ROOT):
        print(f"{name}/: {'kept' if had else 'created'} {d}")
    try: conf = json.loads(cfg_path.read_text(errors="replace"))
    except (OSError, ValueError): conf = {}
    if not isinstance(conf, dict): conf = {}
    for r in needs.report():
        if r["name"] == "systemd-session" or r["found"]: continue
        print(f"cli: {needs.line(r)}")
    missing = []
    lanes = conf.get("lanes") or {}
    site = conf.get("site") or {}
    for name, L in lanes.items():
        if not isinstance(L, dict): continue
        if L.get("key"): _init_key_missing(f"lane {name} key", L["key"], missing)
        elif L.get("tool") == "opencode": _init_key_missing(f"lane {name} opencode key", site.get("opencode_key") or _config.SITE_NEUTRAL["opencode_key"], missing)
    gateway = conf.get("gateway") or {}
    if isinstance(gateway, dict) and gateway.get("url"):
        _init_key_missing("gateway key", gateway.get("key_file") or _settings.get("gateway.key_file", conf), missing)
    prov = (conf.get("sandbox") or {}).get("provider") or []
    if "agent37" in ([prov] if isinstance(prov, str) else prov):
        _init_key_missing("Agent37 key", site.get("agent37_key") or _config.SITE_NEUTRAL["agent37_key"], missing)
    for m in dict.fromkeys(missing): print(m)
    if not needs.systemd_user_ok():
        print("systemd missing: no working user session (systemd-run --user failed); run: loginctl enable-linger $USER, log in again")
    print("next: ./swarm doctor")
    print(f"then edit {cfg_path} for your lane tool and model and run: ./swarm deploy HEAD")


def cmd_doctor(a):
    """No lane: every outside program, found or missing with its install command (--install installs the missing ones here).
    With lanes: one real call each, 3 s apart; prints ok or the exact error tail."""
    as_json = bool(getattr(a, "json", False))
    if getattr(a, "install", False):
        try: lanes = load()["lanes"]
        except SystemExit:
            if _config.active_path().exists(): raise
            lanes = {}
        raise SystemExit(1 if needs.install(lanes, a.all, a.dry_run) else 0)
    if not a.lanes:
        found = needs.report()
        print(json.dumps({"tools": found}) if as_json else "\n".join(needs.line(r) for r in found))
        return
    L = load()["lanes"]; d = str(_config.site_path("doctor_cache")); q = "Reply with the single word OK."
    lanes = a.lanes
    unknown = [x for x in lanes if x not in L]
    if unknown: _fail(f"doctor: unknown lane {unknown[0]}", 2)
    results, bad = [], False
    os.makedirs(d, exist_ok=True)
    pz = _landing_state.json_read(ROOT / "pauses.json", {})
    holds = pz.get("holds", {}) if isinstance(pz, dict) and isinstance(pz.get("holds", {}), dict) else {}
    causes = pz.get("causes", {}) if isinstance(pz, dict) and isinstance(pz.get("causes", {}), dict) else {}
    for lane in lanes:
        v = L[lane]
        t = time.time()
        hold = _config.hold_until(holds, lane, v, t)
        if hold > t:
            keys = [k for k in (lane, v.get("gateway")) if k]
            hk = max(keys, key=lambda k: holds.get(k, 0) or 0) if keys else lane
            cause = causes.get(hk, "provider")
            when = time.strftime("%m-%d %H:%MZ", time.gmtime(hold))
            out = f"held {cause} until {when}"
            bad = True
            results.append({"lane": lane, "ok": False, "rc": 1, "seconds": 0, "output": out})
            if not as_json: print(f"{lane:9} held {cause} until {when}")
            continue
        try:
            if mis := needs.lane_missing(v): raise LookupError(f"missing {mis[0]}: {mis[1]}")
            kind = tools.of(v); env = dict(os.environ)
            if "key" in v: env.update(runner().pool_env(v)); env.pop("OPENCODE_API_KEY", None)
            try: cmd = kind.ask(tools.Job(kind, v, q, cwd=d, limit=100, env=env, swarm=str(tool("swarm", ROOT))))
            except tools.Done as e: cmd = [sys.executable, "-c", f"raise SystemExit({e.detail!r})"]
            answered = None   # an error on stderr with exit 0 is no answer
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, env=env, cwd=d)
                out, rc = (r.stdout + r.stderr).strip(), r.returncode
                answered = re.search(r"\bok\b", r.stdout.replace(q, ""), re.I)
            except subprocess.TimeoutExpired as e:
                part = (e.stdout or "") + (e.stderr or "")
                if isinstance(part, bytes): part = part.decode(errors="replace")
                out, rc = "timeout 120 s" + (("  " + part.strip()) if part.strip() else ""), 124
            except OSError: out, rc = f"cannot run {cmd[0]}; install it or set lanes.{lane}.bin", 127
        except Exception as e:
            out, rc, answered = str(e) if isinstance(e, LookupError) else f"{type(e).__name__}: {e}", 2, None
        ok = rc == 0 and bool(answered); bad = bad or not ok
        results.append({"lane": lane, "ok": ok, "rc": rc, "seconds": round(time.time() - t), "output": re.sub(r"\s+", " ", out[-300:]) if not ok else out})
        if not as_json: print(f"{lane:9} {'ok' if ok else 'FAIL rc=' + str(rc)} {time.time() - t:.0f}s" + ("" if ok else "  " + re.sub(r"\s+", " ", out[-300:])))
        time.sleep(3)
    if as_json: print(json.dumps({"lanes": results, "ok": not bad}))
    if bad: raise SystemExit(1)


def cmd_tidy(a):
    as_json = bool(getattr(a, "json", False))
    summary = _ops().tidy({}, dry=a.dry_run)
    if not as_json: print(summary)
    if a.dry_run:
        f = ROOT / "out" / "tidy-dry.tsv"
        if f.exists():
            n, size = collections.Counter(), collections.Counter()
            for row in f.read_text().splitlines()[1:]:
                _, reason, b = row.split("\t", 2); n[reason] += 1; size[reason] += int(b) if b.isdigit() else 0
            if as_json:
                print(json.dumps({"state": "ok", "summary": summary, "dry_run": True,
                                  "reasons": {r: {"items": n[r], "gb": round(size[r] / 1e9, 2)} for r in size}, "paths": str(f)}))
                return
            for reason, _ in size.most_common(): print(f"{reason}: {n[reason]} item(s), {size[reason] / 1e9:.2f} GB")
            print(f"paths: {f}")
            return
    if as_json: print(json.dumps({"state": "ok", "summary": summary}))


def cmd_run(_=None):
    """The queue runner, what the service unit starts."""
    runner().main()


def cmd_fill(a):
    """Queue standing repo work."""
    importlib.import_module(FILL).main(a.round, a.kinds)


def cmd_tick(a):
    """Every 30 min from a timer: land and nudge READY, write STATUS_NOW.md, post to the bus only for a growing STUCK list."""
    if getattr(a, "json", False):
        buf = io.StringIO()
        ns = argparse.Namespace(**{**vars(a), "json": False})
        with contextlib.redirect_stdout(buf): _cmd_tick(ns)
        print(json.dumps({"state": "ok", "output": buf.getvalue()}))
        return
    _cmd_tick(a)


def _cmd_tick(a):
    st, d = tick_state(), ROOT / "DRAIN"
    ours, pend = d.exists() and d.read_text().startswith("restart"), ROOT / ".restart_pending"
    waiting = ours and pend.exists() and pend_alive(pend)   # a live restart reads a missing DRAIN as "stand down"; a dead pending flag is ignored
    stale = (d.exists() and not waiting and time.time() - d.stat().st_mtime > (300 if ours else MANUAL_DRAIN_S)
             and not (restart_waits(drain_since()) if ours else any((ROOT / "taken").glob("*.md"))))
    if stale:
        d.unlink(); _release.sync_hold(ROOT); print("stale DRAIN cleared")
    if (ROOT / ".restart_since").exists() and not pend.exists(): (ROOT / ".restart_since").unlink(missing_ok=True)   # a crashed waiter's marker goes with its flag
    try: lr_old = time.time() - ready_path(ROOT).stat().st_mtime > 2700
    except OSError: lr_old = True
    if lr_old: cmd_land(a)
    if shutil.which(nudge.CRSS): cmd_nudge(a)
    if _settings.get("sandbox.ssh.mirror_list"): mirror.tick_sync(ROOT, tool("scripts/box/mirror_sync.py", ROOT))
    stuck = len((ROOT / "STUCK.md").read_text().strip().splitlines()) if (ROOT / "STUCK.md").exists() else 0
    if stuck > st["stuck"]:
        bus = _config.site_path("bus")
        if bus:
            args = ["python3", str(bus), "post", "--idempotency-key", f"swarm-stuck-{stuck}", "--sender", "swarm-tick",
                    "--recipient", recipient.bus_recipient(_config.site("launcher")), "--kind", "report",
                    "--summary", f"swarm: STUCK list now {stuck} (was {st['stuck']}); see STUCK.md",
                    *recipient.meta_evidence_args("swarm-tick")]
            recipient.run_notice(args, strict=True, cwd=bus.parents[1], capture_output=True)
        st["stuck"] = stuck
    tmp = ROOT / f".tick.json.{os.getpid()}.tmp"; tmp.write_text(json.dumps(st)); os.replace(tmp, ROOT / "tick.json")
    b = io.StringIO()
    with contextlib.redirect_stdout(b): cmd_status(a)
    (ROOT / "STATUS_NOW.md").write_text(b.getvalue()); print(b.getvalue(), end="", flush=True)
    subprocess.run(_swarm("ops"))


def cmd_notify(a):
    """Manage notify.json watches for ops_loop landed_notify."""
    changed = recipient.watch_command(notify_load(), a.action, getattr(a, "prefix", ""), getattr(a, "to", None),
                                    getattr(a, "sender", None), as_json=getattr(a, "json", False))
    if changed: notify_save(changed)


def _swarm(*args):
    """Another `swarm` command as its own process, so it keeps its guards and locks."""
    return [sys.executable, str(tool("swarm", ROOT)), *args]
