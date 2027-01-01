"""Status and report verbs: status, pulse, top, quota, telemetry, stats, bench, digest and token reports."""

def status_rows(hours=2, since_restart=False):
    """STATUS rows for this root; ops_loop calls this through the swarm module."""
    return sr.status_rows(ROOT, hours, since_restart)


def latest_rows_all(tail=6000):
    """{job id: last status row}; tail=0 searches the whole ledger."""
    return _history.latest_rows_all(ROOT, tail)


def untraced_done():
    """done/*.md from 24 h with no status row."""
    return sr._untraced_done(ROOT)


def cmd_quota_pulse(_):
    """Quota pulse: every lane's windows, used %, target, next reset and meter age, then the fair VALUE block."""
    for line in quota_pulse_lines(load(), ROOT): print(line)
    P = reports
    try:
        import datetime as _dt, sqlite3 as _sq
        conf, now, db = load(), _dt.datetime.now(_dt.timezone.utc), db_path(ROOT)
        con = _sq.connect(f"file:{db}?mode=ro", uri=True) if db.exists() else None
        try: rows, band = P.value_rows(conf, now, ROOT, con)
        finally:
            if con: con.close()
        P.save_value(rows, band, ROOT, now); print("\n".join(P.value_lines(rows, band)))
    except Exception as e: print(f"value: {type(e).__name__}: {e}")
    for label, fn in (("study", lambda: print("\n".join(P.study_lines(ROOT, 7)))),
                      ("daily scorecard", lambda: (ls := P.daily_lines(ROOT, 4)) and print("\n".join(ls)))):
        try: fn()
        except Exception as e: print(f"{label}: {type(e).__name__}: {e}")


def cmd_quota_value(a):
    """Value per provider from the meter change between readings and the work between them; --read reads the APIs and asks Chrome for page-only lanes."""
    import datetime as _dt
    conf = load(); now = time.time(); nowd = _dt.datetime.fromtimestamp(now, _dt.timezone.utc)
    if getattr(a, "read", False):
        try: print(probe.quota_snapshot(ROOT, conf, now=now, chrome=not getattr(a, "no_send", False)))
        except Exception as e: print(f"quota read: {type(e).__name__}: {e}")
        if _telemetry.db_path(ROOT).exists():
            try:
                con = _telemetry.connect(); _telemetry.ingest_meter_readings(con, ROOT, conf.get("lanes") or {}, nowd); con.commit(); con.close()
            except Exception as e: print(f"meter ingest: {type(e).__name__}: {e}")
    con = None
    if _telemetry.db_path(ROOT).exists():
        try: con = _telemetry.open_ro(ROOT)
        except Exception: con = None
    try: rows_ = reports.provider_value_rows(conf, ROOT, nowd, con=con)
    finally:
        if con: con.close()
    path = reports.save_provider_value(rows_, conf, ROOT, nowd, out=getattr(a, "out", None))
    print("\n".join(reports.provider_value_lines(rows_)))
    print(f"value per provider -> {path}")


def cmd_meter(a):
    """Operator meter update: swarm meter LANE reset | used=NN. Writes one dated METERS.md line, persists the reading and clears a real quota block on reset."""
    action = getattr(a, "value", None)
    action = getattr(a, "action", None) if action is None else action
    print(probe.operator_meter(ROOT, load(), a.lane, action))


def host_held(root):
    """True while the runner's host-load hold stands (over load_stop or low memory)."""
    try: return runner()._host_held(root)
    except Exception: return False   # no runner wired in: nothing holds


def quota_closed(lane, conf_lane):
    """True while the lane's own quota gate keeps the runner from starting work on it (paid halt, plan used up, its meter)."""
    try:
        R = runner()
        return bool(R.paid_halted(lane) or R.used_up(conf_lane, lane) or (tools.of(conf_lane).plan_stop and not R.devin_ok(lane))
                    or (R.go_plan_lane(lane) and not R.go_ok()) or R.plan_used(lane) >= 98)
    except Exception: return False


def host_hold_line(conf, root, queued, run=None):
    """'held: host load L, boxes B busy, ...': what the waiting briefs wait for during a host hold, else ''."""
    try:
        if not host_held(root): return ""
        R = runner(); lanes_conf = conf.get("lanes", {}); lanes = sorted(k for k, v in lanes_conf.items() if tools.of(v).any_model)
        live = lambda name: f.read_text().strip() if (f := root / "live" / name).is_file() else ""
        busy, ssh = live("a37_busy"), sum(1 for l in live("ssh_dids").splitlines() if l.strip())
        if ssh:
            m = re.fullmatch(r"(\d+)(/.*)?", busy)
            busy = f"{int(m[1]) + ssh}{m[2] or '/?'}" if m else str(ssh)
        boxes = bool(re.match(r"[1-9]", busy)) or offload.boxes_configured() or bool(offload._own_providers())   # an idle "0/N" is written without any box
        base = f"held: host load {os.getloadavg()[0]:.0f}" + (f", boxes {busy or '?'} busy" if boxes else f" (schedule.load_stop {_settings.load_stop(conf):g})")
        if run is None: run = running_by_lane(conf, root)
        total, running = int((conf.get("schedule") or {}).get("total") or 0), sum(run.values())
        if total and running >= total:
            over = f" ({running - total} over schedule.total: jobs that started before a cap/total change or reattached boxes)" if running > total else ""
            return f"{base}, swarm full {running}/{total}{over}"
        caps = {k: v.get("cap") or 0 for k, v in lanes_conf.items() if (v.get("cap") or 0) > 0}
        if caps and all(run.get(k, 0) >= cap for k, cap in caps.items()): return f"{base}, lanes full"
        if not boxes: return base
        host, box, full, repo, tops = 0, 0, 0, 0, {"": ""}
        for p in (root / "queue").glob("*.md"):
            try:
                h, body = header(p.read_text(errors="replace"))
                if h.get("session"): continue
                want, cwd, opts = h.get("lane", "any").strip(), h.get("cwd", ""), _brief.options(h)
                if cwd not in tops: tops[cwd] = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
                top = tops[cwd]; blocked = "" if p.name.startswith("rv") else R.queued_block(p, root)
                if blocked and not blocked.startswith("hold"): repo += 1; continue   # a repo cap or an overlap holds it, not a box; take() caps no review
                cands = [want] if want in lanes_conf else lanes
                room = [c for c in cands if c not in lanes_conf or lanes_conf[c].get("cap") is None or run.get(c, 0) < (lanes_conf[c].get("cap") or 0)]
                if opts.get("after") and R.after_block(p.stem, opts["after"]): repo += 1; continue   # waits for its job, not for the load
                boxed = bool(top) and not R.host_only(p.stem, opts, cwd, body)
                if boxed and (why := getattr(R, "box_block_reason", None)): room = [c for c in room if not why(c)]   # a free host-only lane is no room for box work
                if not room: full += 1; continue
                if boxed: box += 1
                else: host += 1
            except Exception: continue
        if (full or repo) and not host and not box: return f"{base}, nothing waits for load: {full} on full lanes, {repo} on repo limits"
        return f"{base}, {host} host only (held by load), {box} box eligible"
    except Exception: return ""


def lane_why(lane, v, now=None, bounds=None):
    """A few words why a held or zero-cap lane is skipped, else ''."""
    now = time.time() if now is None else now
    pz = _landing_state.json_read(ROOT / "pauses.json", {}); holds, causes = (pz.get("holds", {}), pz.get("causes", {})) if isinstance(pz, dict) else ({}, {})
    for k in (lane, v.get("gateway")):
        if k and holds.get(k, 0) > now: return f"held {causes.get(k, 'provider')}"
    if (v.get("cap") or 0) > 0: return ""
    if bounds and not any(bounds): return "off (bounds 0)"
    t = _landing_state.json_read(ROOT / "tune_state.json", {}); park = (t.get("provider_park") or {}).get(lane) if isinstance(t, dict) else None
    if park: return f"park {max(0, round((park.get('until', now) - now) / 60))}m"
    try: tune = (ROOT / "POOL_TUNE.tsv").read_text(errors="replace").splitlines()
    except OSError: tune = []
    c = next((c for l in reversed(tune) if len(c := l.split("\t")) >= 5 and c[1] == lane), ())   # newest line only: older ones are out of date
    return "cap 0: " + c[4][:40] if c and c[3] == "0" else "cap 0"


def queue_waits_line(root=None, hold=""):
    """One line naming what the queue waits on (lane caps, host load, repo limits) from the runner's skip-counter; '' when nothing waits.
    hold: host_hold_line's text, which knows whether load is the limit."""
    try: log = (pathlib.Path(root or ROOT) / "OPS_LOOP.log").read_text(errors="replace").splitlines()
    except OSError: return ""
    m = {k: int(v) for k, v in re.findall(r"([a-z_]+)=(\d+)", next((l for l in reversed(log) if "tick skip-counter" in l), ""))}
    waits = [f"{m['starved_peers']} on lane caps"] if m.get("starved_peers") else []
    if host_held(root or ROOT) and not re.search("swarm full|lanes full|nothing waits for load", hold): waits.append("host load")
    if (repo := m.get("repo_cap", 0) + m.get("overlap", 0)): waits.append(f"{repo} on repo limits")
    return "queue waits: " + ", ".join(waits) if waits else ""


def running_by_lane(conf=None, root=None):
    """Live running jobs per lane: every taken/ brief by its latest status row (any age), else its lane header."""
    return sr._running(pathlib.Path(root or ROOT), (conf or load()).get("lanes", {}))


PINNED_STALL_S = 600


def _old_pins(root, lanes, now, want):
    """[(id, lane, age_s)] oldest first: briefs queued 10 min whose lane header names a configured lane that want(lane, conf) accepts."""
    now, out = time.time() if now is None else now, []
    for p in (root / "queue").glob("*.md"):
        try: lane, age = header(p.read_text(errors="replace"))[0].get("lane", "any").strip(), now - p.stat().st_mtime
        except OSError: continue
        if age >= PINNED_STALL_S and lane in lanes and want(lane, lanes[lane]): out.append((p.stem, lane, int(age)))
    return sorted(out, key=lambda x: (-x[2], x[0]))


def pinned_stalls(conf=None, running=None, now=None, root=None):
    """Pinned queued briefs with free cap not started after 10 min; none during a host hold."""
    root = pathlib.Path(root or ROOT); R = (conf or load()).get("lanes", {})
    run = running if running is not None else running_by_lane({"lanes": R}, root)
    pz = _landing_state.json_read(root / "pauses.json", {}); holds = pz.get("holds", {}) if isinstance(pz, dict) else {}
    if host_held(root): return []
    return _old_pins(root, R, now, lambda lane, v: run[lane] < (v.get("cap") or 0) and not _config.lane_held(holds, lane, v, time.time() if now is None else now) and not quota_closed(lane, v))


def parked_pins(conf=None, now=None, root=None):
    """Pins the runner never re-lanes (keep_pins: always, or pinned_only) on a cap-0 lane."""
    return _old_pins(pathlib.Path(root or ROOT), (conf or load()).get("lanes", {}), now, lambda lane, v: not v.get("cap") and (_settings.lane(v, "keep_pins") == "always" or v.get("pinned_only")))


COVERAGE_WARNINGS_S = 3600


def status_coverage_warnings():
    """Coverage warnings for swarm status (cached up to an hour)."""
    return views.coverage_warnings(ROOT, _telemetry, COVERAGE_WARNINGS_S)


def _queue_lane_counts(root):
    """Queued brief count per lane; a brief that vanishes between listing and read is skipped."""
    q = collections.Counter()
    for p in (root / "queue").glob("*.md"):
        try: q[header(p.read_text(errors="replace"))[0].get("lane", "any")] += 1
        except OSError: continue
    return q


PROVIDER_ORDER = ("free", "plan", "credit", "pay per use", "unknown")


def _provider_bill(v):
    """free, plan, credit (promo), pay per use (payg) or unknown, from core/quota.py's free and billing tests."""
    if _quota.is_free_lane(v) or _quota.lane_kind(v) == "free": return "free"
    return {"plan": "plan", "promo": "credit", "payg": "pay per use"}.get(_quota.billing(v), "unknown")


def _provider_privacy(v):
    return {"any": "yes", "public": "no", "safe": "safe list"}.get(v.get("privacy") or "any", "unknown")


def provider_entries(conf, run=None):
    """One dict per lane: provider, model, free, lane, private_repos, run_cap, state; free first then plan, credit, payg, unknown, on lanes first."""
    R = conf.get("lanes", {}); run = run or {}
    out = []
    for lane, v in R.items():
        m = str(v.get("model") or "")
        why = lane_why(lane, v, bounds=conf.get("bounds", {}).get(lane))
        state = why or "on"
        out.append({"provider": v.get("provider") or v.get("gateway") or "-", "model": (m.split("/", 1)[-1] if "/" in m else m) or "-",
                    "free": _provider_bill(v), "lane": lane, "private_repos": _provider_privacy(v),
                    "run_cap": f"{run.get(lane, 0)}/{v.get('cap') or 0}", "state": state})
    rank = {w: i for i, w in enumerate(PROVIDER_ORDER)}
    return sorted(out, key=lambda r: (rank.get(r["free"], len(PROVIDER_ORDER)), 0 if r["state"] == "on" else 1))


def provider_row(r):
    return " | ".join(str(r[k]) for k in ("provider", "model", "free", "lane", "private_repos", "run_cap", "state"))


def provider_table(conf, run=None):
    rows = provider_entries(conf, run)
    return [" | ".join(("provider", "model", "free?", "lane", "private repos?", "run/cap", "state"))] + [provider_row(r) for r in rows]


def free_pool_line(conf, run=None, rows=None):
    run = run or {}; rows = provider_entries(conf, run) if rows is None else rows
    free = [r for r in rows if r["free"] == "free"]
    fr = sum(run.get(r["lane"], 0) for r in free)
    fc = sum((conf.get("lanes", {}).get(r["lane"]) or {}).get("cap") or 0 for r in free)
    opened = sum(1 for r in free if r["state"] == "on")
    return f"free pool: {fr}/{fc} running, {opened} of {len(free)} lanes open; all providers and models: swarm status --providers"


def cmd_status(a):
    conf = load(); R = conf["lanes"]; ids = getattr(a, "ids", None)
    if getattr(a, "mine", False) and not ids:
        who = recipient.asker(env=os.environ)
        if not who: _fail("status --mine: no caller name (set BUS_SENDER or CRSS_SESSION)")
        print("id\tstate\tlane\tage")
        for tid, state, lane, age in views.mine_lines(ROOT, who): print(f"{tid}\t{state}\t{lane}\t{age}m")
        return
    if getattr(a, "providers", False) and not ids and not getattr(a, "json", False):
        print("\n".join(provider_table(conf, running_by_lane(conf)))); return
    try: out = _history.status_extra(ROOT, conf, a)
    except ValueError as e: _fail(str(e))
    if out is not None: out and print(out); return
    if getattr(a, "json", False) and not ids:
        snap = sr.snapshot(ROOT, conf); snap["providers"] = provider_entries(conf, running_by_lane(conf))
        print(json.dumps(snap, indent=1)); return
    if ids:
        lr = _ready; lr.ROOT = ROOT; rows = latest_rows_all(); out = []
        bounces = None
        for tid in ids:
            c = rows.get(tid)
            queued = (ROOT / "queue" / f"{tid}.md").exists()
            why = held_why(tid) if queued else ""
            if not c:
                eta = queue_eta(tid)
                if not eta and bounces is None:
                    bounces = _brief.brief_bounces(ROOT, set(ids))
                out.append({"id": tid, "note": eta or bounces.get(tid) or "no STATUS row"})
                continue
            show = [x if i != 3 or x != "no_work" else "NOWORK" for i, x in enumerate(c[:7])]
            rec = dict(zip(("time", "lane", "id", "status", "detail", "run", "log"), show + ["-"] * (7 - len(show))))
            if not re.fullmatch(r"\d+s", rec["run"]): rec["run"] = "-"
            out.append({**rec, "rv": lr.verdict('rv', tid) or '-', "rv2": lr.verdict('rv2', tid) or '-', **({"held": why} if why else {})})
        if getattr(a, "json", False): print(json.dumps(out, indent=1)); return
        for r in out:
            if "note" in r: print(f"{r['id']}: {r['note']}"); continue
            held = r.pop("held", ""); *cells, rv, rv2 = r.values()
            print("\t".join(cells) + f"\trv={rv}\trv2={rv2}" + (f"\t{held}" if held else ""))
        return
    full = getattr(a, "all", False)
    if (m := _mirror.line(ROOT)): print(m)
    q = _queue_lane_counts(ROOT)
    rows = list(status_rows(2, True)); run = running_by_lane(conf)
    since = sh("systemctl", "--user", "show", _settings.get("ops.service_unit"), "-p", "ActiveEnterTimestamp", "--timestamp=utc").split("=", 1)[-1]
    print(f"queue {sum(q.values())} ({", ".join(f'{k} {v}' for k, v in q.most_common())})  load {open('/proc/loadavg').read().split()[0]}  up since {since}")
    print(sr.saved_work_disk(ROOT))
    if line := _ops_state.boxload_line(_landing_state.json_read(ROOT / "ops_state.json", {})): print(line)
    try: print("\n".join(l for l in (ROOT / "PULSE.md").read_text(errors="replace").splitlines() if l.startswith(("done but not landed", "-- weekly better?"))))   # pulse lines the status read needs
    except (OSError, StopIteration): pass
    for line in (held_why(), hold := host_hold_line(conf, ROOT, q, run), queue_waits_line(ROOT, hold)):
        if line: print(line)
    from swarm.core import release as _release
    for line in _release.upgrade_lines(ROOT): print(line)
    from swarm.core import claim as _claim
    pend = ROOT / ".restart_pending"
    if pend.exists() and pend_alive(pend) and any((ROOT / "queue").glob("*.md")):
        still = restart_waits(drain_since())
        print(f"a restart is waiting quietly: {len(still)} running job(s) it would cut off" + (f" ({', '.join(still[:5])})" if still else ""))
    lim = [f"{l} {q.get(l, 0)} queued, run {run.get(l, 0)}/{v.get('cap') or 0} at cap" for l, v in R.items() if q.get(l, 0) and (v.get("cap") or 0) and run.get(l, 0) >= (v.get("cap") or 0)]
    if lim: print("queue lane-limited: " + "; ".join(lim))
    if full: print(briefs_line())
    print(sr.failure_causes_line(ROOT))
    red = []
    print(f"{'lane':9} {'run/cap':8} {'ok':<3} {'stop':<4} {'fail':<4} {'requeue':<7} {'ok%':>3}   (since restart, max 2 h)")
    for lane, v in R.items():
        c = status_counts(rows, lane); done = c["ok"] + c["fail"]
        bad = bool(done >= 4 and c["ok"] * 2 < done and v["cap"])
        if bad: red.append(lane)
        bl, why = probe.boost_line(v), lane_why(lane, v, bounds=conf.get("bounds", {}).get(lane))
        mis = needs.lane_missing(v)
        if mis: why = "  ".join(filter(None, (why, f"unusable: missing {mis[0]} (install: {mis[1]})")))
        line = (f"{lane:9} {run[lane]}/{v['cap']:<6} {c['ok']:<3} {c['stop']:<4} {c['fail']:<4} {c['requeue']:<7} {(100 * c['ok'] // done if done else 0):>3}%"
                + ("  RED" if bad else "") + (f"  {bl}" if bl else "") + (f"  {why}" if why else ""))
        print(line)
    print(free_pool_line(conf, run))
    print(feed.status_line(R, ROOT)); print(_feedback.feedback_line(ROOT))
    if full:
        try:
            if _w := status_coverage_warnings():
                lanes = ", ".join(w.split("WARNING: ")[-1].split(" ")[0] for w in _w)
                print(f"telemetry coverage: {len(_w)} lanes under 90% filled for model, thinking, fast or billing in 48 h (swarm sql \"SELECT * FROM v_coverage WHERE win='48h'\"): " + lanes)
        except Exception as exc: logging.getLogger(__name__).debug("coverage warnings failed: %s", type(exc).__name__)
        ops = _landing_state.json_read(ROOT / "ops_state.json", {}); ops = ops if isinstance(ops, dict) else {}
        loops, steps = ops.get("model_loops", {}), ops.get("loops", {})
        names = [n for n in dict.fromkeys(["self_improve", "draft", "surge", *loops]) if n != "fill"]
        print("model loops: " + "; ".join(f"{n} {float((steps.get('model:' + n) or {}).get('interval_h', 24)):g}h last={(loops.get(n) or {}).get('result') or '-'}" for n in names))
        gm = go_meter(ROOT / "METERS.md")
        if gm: print(go_summary(gm))
        for line in quota_pulse_lines(conf, ROOT): print(line)
    try: ready = ready_rows(ROOT)
    except OSError: ready = []
    ready = [r for r in ready if len(r) > 5 and r[5] == "READY"]
    seen = _landing_state.json_read(ROOT / "nudged.json", {}); seen = seen if isinstance(seen, dict) else {}
    age = lambda b: ((seen[b].get("at", 0) if isinstance(seen[b], dict) else seen[b]))
    labels = ", ".join(f"{r[1].removeprefix('lane/').removesuffix('-swarm')}({'nudged ' + str(int((time.time() - age(r[1])) / 3600)) + 'h ago' if r[1] in seen else 'not nudged'})" for r in ready[:8])
    print(f"READY {len(ready)}: {labels}")
    try: print(_branch.status_line(ROOT, len(ready)))
    except ImportError: print(f"train: READY {len(ready)}, resolving 0, tested 0, merged today 0")
    stuck = (ROOT / "STUCK.md").read_text().strip().splitlines() if (ROOT / "STUCK.md").exists() else []
    print(f"STUCK {len(stuck)}" + "".join("\n  " + s[:140] for s in stuck[-3:]))
    stalls = pinned_stalls(conf, run)
    if stalls: print("STALLED pinned queued >10m with free cap: " + ", ".join(f"{i} ({lane}, {age // 60}m)" for i, lane, age in stalls[:8]))
    if parked := parked_pins(conf): print("PARKED pin, lane cap 0, waits until you repin or raise the cap: " + ", ".join(f"{i} ({lane}, {age // 60}m)" for i, lane, age in parked[:8]))
    if full:
        loose = untraced_done(); shown, more = loose[:5], max(0, len(loose) - 5)
        print(f"done 24 h no STATUS row: {len(loose)}" + (f" ({', '.join(shown)}{f', +{more} more (swarm ls)' if more else ''})" if loose else ""))
    print("next: " + ("; ".join([f"swarm doctor {x}" for x in red] + (["read STUCK.md"] if stuck else [])) or "nothing"))
    requeue = sum(1 for r in rows if len(r) > 2 and r[2] != "-" and outcome(r) == "requeue")
    ages = restart_ages(status_rows(2))
    if full:
        print(f"outage rows 2 h: {sum(1 for r in rows if r[3] == 'outage')}; "
              f"rate-limit waits 2 h: {sum(1 for r in rows if r[3].startswith('rate'))}; "
              f"graceful stop/requeue rows 2 h: {requeue}; "
              f"resumed attempts (-cont starts) 2 h: {resumed_attempts(rows)}; "
              f"restart kills 2 h: {len(ages)} ({sum(a >= 600 for a in ages)} over 10 min)")


def cmd_pulse(a):
    """One-screen swarm picture from the telemetry DB, meters, provider_costs and newest QUOTA_CHROME report.
    Without --fresh (and without a live-path flag) print the tick's status snapshot file: under 2 s."""
    live = getattr(a, "fresh", False) or getattr(a, "lane", None) or getattr(a, "json", False) or getattr(a, "hours", 24) not in (None, 24)
    if not live:
        snap = ROOT / "PULSE_SNAPSHOT.md"
        try:
            text = snap.read_text()
        except (OSError, UnicodeDecodeError):
            pass   # no snapshot yet (or unreadable): fall through to the live picture
        else:
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
            sys.stdout.write(f"snapshot age {max(0, int((time.time() - snap.stat().st_mtime) / 60))} min\n")
            return
    args = ["--json"] if getattr(a, "json", False) else []
    if getattr(a, "lane", None): args += ["--lane", a.lane]
    if getattr(a, "hours", None): args += ["--hours", str(a.hours)]
    pulse.main(args)


def top_stops():
    """The holds only the runner can name, in the words swarm status uses."""
    conf = load(); run = running_by_lane(conf)
    pins, parked = pinned_stalls(conf, run), parked_pins(conf)
    out = [held_why(), host_hold_line(conf, ROOT, _queue_lane_counts(ROOT), run)]
    closed = [l for l, v in conf["lanes"].items() if v.get("cap") and quota_closed(l, v)]
    if closed: out.append(f"lanes closed by their quota gate: {', '.join(closed)}")
    if pins: out.append(f"{len(pins)} pinned briefs wait on a lane with room")
    if parked: out.append(f"{len(parked)} pinned briefs wait on a lane that is off")
    return out


def cmd_top(a):
    """The whole swarm on one screen, stops first."""
    try: _telemetry.ready()
    except SystemExit: pass
    args = ["--json"] if a.json else []
    if a.watch is not None: args += ["--watch", str(a.watch)]
    _top.main(args, extra_stops=top_stops)


def cmd_ui(a):
    return _ui.main([x for k in ("root", "host", "port") if getattr(a, k) is not None for x in (f"--{k}", str(getattr(a, k)))])


def cmd_tokens(a):
    args = ["--no-transcripts"] if a.no_transcripts else []
    for name in ("db", "out", "today", "days"):
        if getattr(a, name): args += [f"--{name}", getattr(a, name)]
    tokens.main(args)


def cmd_digest(a):
    """Write the zero-token daily swarm digest and refresh PULSE.md for the operator menu."""
    ops_loop = _ops()
    text = ops_loop.write_daily_digest()
    if getattr(a, "print_out", False):
        print(text)
    else:
        print(f"wrote DIGEST.md, PULSE.md and reports/DIGEST_{time.strftime('%F', time.gmtime())}.md")


def cmd_sql(a):
    """Read-only SELECT on the telemetry DB (jobs, lands, lane_hist, views v_provider, v_speed, v_cost, v_plan_use, v_failures,
    v_coverage, lane_day, lane_model_day, lane_hour); tab-separated with a header."""
    views.sql_view(_telemetry, "sql", a.query, as_json=getattr(a, "json", False))


def cmd_study(a):
    """The token-usage study and rework per UTC day, then the north star per operator-zone day (tokens per landed job, n, coverage)."""
    d = getattr(a, "days", 7) or 7; views.study_view(_telemetry, d); print("\n".join([*reports.north_star_lines(days=d, tele=_telemetry), reports.rework_line(d)]))


def cmd_telemetry(a):
    """swarm telemetry backfill [--dry-run] | swarm telemetry export --hours 48 [--out FILE] | rebuild-claude [--since DATE]: fill old rows; public JSON export; rebuild the Claude usage tables."""
    if getattr(a, "action", None) == "export":
        try: data = _telemetry.export(hours=getattr(a, "hours", 48) or 48, out=getattr(a, "out", None), root=a.root, db=a.db)
        except Exception as e: sys.exit(f"swarm telemetry export: {type(e).__name__}: {e}")
        if not getattr(a, "out", None): print(json.dumps(data, indent=2))
        return
    if getattr(a, "action", None) == "rebuild-claude":
        rep = _telemetry._ingest.rebuild_claude_usage(root=a.root, db=a.db, since=getattr(a, "since", "2026-12-14") or "2026-12-14")
        print(" ".join(f"{k}={v}" for k, v in rep.items()))
        return
    rep = _telemetry.backfill(dry=a.dry_run, root=a.root, db=a.db)
    for c, (before, after) in rep.pop("nulls").items(): print(f"{c}\t{before}\t{after}")
    print(" ".join(f"{k}={v}" for k, v in rep.items()))


def cmd_ab(a):
    """On vs off for one lane lever over the last 24 h (settings_summary): swarm ab LANE boost|speed|variant|model|surge (lane any = all lanes)."""
    if a.lane not in ("any", "all", "*", *load()["lanes"]): _fail(f"ab: unknown lane {a.lane!r} (lanes: any, {', '.join(sorted(load()['lanes']))})")
    views.ab_view(_telemetry, a.lane, a.lever, as_json=getattr(a, "json", False))


def _usage_report():
    """Command and duty step usage from the telemetry store: most used, slowest in total and commands never used in 30 days."""
    rows = _telemetry.usage_rows()
    commands = [r for r in rows if r[0] == "command"]
    print("most used commands, 30 days")
    for _kind, verb, runs, seconds, failures in commands[:10]:
        print(f"{verb}\t{runs}\t{seconds}s\t{failures} failed")
    print("\nslowest in total, 30 days")
    for kind, verb, runs, seconds, _failures in sorted(rows, key=lambda r: r[3], reverse=True)[:10]:
        print(f"{kind} {verb}\t{seconds}s\t{runs} runs")
    never = sorted(_command_names() - {"help"} - {r[1] for r in commands})
    print("\nnever used in 30 days")
    print(" ".join(never) if never else "-")


def cmd_regress(a):
    """Regression alarms: each metric now/baseline/verdict against its 7-day baseline; read-only, sends nothing."""
    import swarm.addons.regress as reg
    import datetime as dt
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    comp = reg.compare(ROOT, now)
    if getattr(a, "json", False):
        print(json.dumps({k: {kk: vv for kk, vv in r.items()} for k, r in comp.items()}, default=str))
        return
    for m in reg.METRICS:
        r = comp[m["name"]]
        verdict = "missing" if r["missing"] else ("flagged" if r["flagged"] else "ok")
        print(f"{m['name']:16} now {r['now']} baseline24h {r['base_24h']} baseline1h {r['base_last_hour']} verdict {verdict}")


def cmd_stats(a):
    """The article numbers as one JSON object, read-only, for the MCP server: settings_summary rows (provider/lane, model and each lever)
    plus `results`, every finished attempt split complete / waiting / replaced / not done. swarm stats [--window 7d] [--since DATE] [--lane L] [--lever X].
    --usage prints command and duty step counts from the telemetry store instead."""
    if getattr(a, "usage", False): return _usage_report()
    if a.merged: return print(scorecard.merged_rate())
    try: views.stats_view(_telemetry, scorecard.SUMCOLS, a.window, a.lane, a.lever, getattr(a, "since", None))
    except ValueError as e: _fail(f"stats: {e}")


def cmd_fails(a):
    """Recent failures from the telemetry DB with cause, blame, detail and brief_head; filters --submitter and --cause."""
    views.fails_view(_telemetry, ROOT, a.submitter, a.cause, getattr(a, "limit", 30), as_json=getattr(a, "json", False))


def cmd_bench(a):
    """Daily per-lane bench and charts from the telemetry views (lane_day), windowed rows only: swarm bench [--days 7] [--lane L] [--out DIR writes LANE_BENCH.md/.tsv and TOKEN_STUDY.md]."""
    d = getattr(a, "days", 7) or 7
    if getattr(a, "out", None):
        md, tsv = _bench.bench_write(_telemetry, a.out, d); study = _bench.study_write(_telemetry, a.out, d)
        print(f"wrote {md}, {tsv} and {study}"); return
    _bench.bench_view(_telemetry, d, getattr(a, "lane", None), as_json=getattr(a, "json", False))


def cmd_costbench(_): _operator.costbench(ROOT, tokens.run_summary)
