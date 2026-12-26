"""swarm CLI: subcommands, argument parsing and report/status formatting. The flat `swarm` script injects the
still-flat helpers (routing, feed, run, ...) as its own globals and re-homes these functions, so a
monkeypatch on the `swarm` module still reaches them; this module imports only the standard library and swarm.*."""
import argparse, collections, contextlib, io, json, os, pathlib, re, shutil, subprocess, sys, tempfile, time
from swarm.core import allocator as _allocator, brief as _brief, campaign as _campaign, config as _config, derived as _derived, history as _history, mirror as _mirror, notify as _notify, queue as _queue, release as _release, reviews as _reviews
from swarm.core.landing import batch as _landing_batch, state as _landing_state, archive as _archive
from swarm.adapters import probe
from swarm.addons import bench as _bench, media, operator as _operator, pulse, reports, research as _research, scorecard, tokens, unlanded, views
from swarm.boxes import agent37, hamster, offload, mirror

class _Hooks:
    """Lazy module lookup for the still-flat helpers; `swarm` installs resolve."""
    resolve = None

    def __getattr__(self, name):
        return _Hooks.resolve(name)

hooks = _Hooks()

KEYS = set(_config.HEADER_KEYS)
MAX_BRIEF = _brief.MAX_BRIEF

TEMPLATE = """Brief format (copy, save as <id>.md, check with `swarm lint-brief F && swarm add F`):

cwd: /absolute/path/to/repo
lane: any
One change in this repo, under about 20 minutes: what to do, the one narrow test to run, and what to leave behind (a commit on your branch, or the named report file).

Lines 1 and 2 are always cwd: then lane: (any, or a lane name). Optional lines go directly under lane:
tier: 0|1|2, priority: INT (default 5, higher first), by: NAME (who asked), where: host (only when a box cannot do it: a box gets the repo and every branch the brief names; say why in host_why:, else the pin may be dropped)|sandbox|sandbox-or-local, run:, collect:, paths:, model:, parallel: yes, frame: none|NAME, campaign: ID
check: CMD (must exit 0 before ok), output: PATH (an ok job must leave it), review: none|owner (no auto rv; owner keeps it for its owner), worktree: NAME, branch: NAME, session: NAME (interactive crss session)
after: ID[,ID] (start only once those jobs ended ok); rv-* briefs: repo: DIR and commit: SHA (reviewed there if the cwd worktree is gone)
No new docs, no review briefs (rv-* only for a branch about to merge), few tests, verify the real thing end to end."""

def sh(*a):
    try: return subprocess.run(a, capture_output=True, text=True, timeout=30, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}).stdout.strip()
    except (OSError, subprocess.SubprocessError): return ""

def header(text):
    """Parse a brief into (headers, body)."""
    return _brief.parse_headers(text)

def _fail(msg, code=2):
    """One error line on stderr and a crss exit code (2 usage/unknown/refused, 1 failed)."""
    print(msg, file=sys.stderr)
    raise SystemExit(code)

PLACES = ("taken", "queue", "done", "queue-parked")

def brief_lookup(tid, *dirs):
    """(place, path, text) of the first tid.md in dirs, else (None, None, "")."""
    for d in dirs or PLACES:
        p = ROOT / d / f"{tid}.md"
        try: return d, p, p.read_text(errors="replace")
        except OSError: continue
    return None, None, ""

def brief_header(tid, *dirs):
    d, p, text = brief_lookup(tid, *dirs)
    return d, p, (header(text)[0] if text else {})

def _id(a):
    return a.id[:-3] if a.id.endswith(".md") else a.id

def _txt(a):
    return " ".join(getattr(a, "text", []) or []).strip()

def status_rows(hours=2, since_restart=False):
    """STATUS rows for this root; ops_loop calls this through the swarm module."""
    return sr.status_rows(ROOT, hours, since_restart)

def latest_rows_all(tail=6000):
    """{job id: last status row}; tail=0 searches the whole ledger."""
    return _history.latest_rows_all(ROOT, tail)

def untraced_done():
    """done/*.md from 24 h with no status row and not named in a verdict file."""
    verdicts = []
    for f in ROOT.glob("DUET*VERDICTS*.md"):
        try: verdicts.append(f.read_text(errors="replace"))
        except OSError: pass
    return [tid for tid in sr._untraced_done(ROOT) if not any(re.search(rf"(?<![\w-]){re.escape(tid)}(?![\w-])", t) for t in verdicts)]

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

def cmd_meter(a):
    """Operator meter update: swarm meter LANE reset | used=NN. Writes one dated METERS.md line, persists the reading and clears a real quota block on reset."""
    action = getattr(a, "value", None)
    action = getattr(a, "action", None) if action is None else action
    print(routing.operator_meter(ROOT, load(), a.lane, action))

def host_held(root):
    """True while the runner's host-load hold stands (over load_stop or low memory)."""
    load = os.getloadavg()[0]
    try: avail = int(re.search(r"MemAvailable:\s+(\d+)", open("/proc/meminfo").read()).group(1))
    except Exception: avail = 1 << 30
    try: high, low = hooks.run.load_limits()
    except Exception: return False   # no runner wired in: nothing holds
    if load > high or avail < 4_000_000: return True
    if load <= low: return False
    last = next((r.status for r in reversed(_history.rows(sr.status_file(root))) if r.lane == "host" and r.status in ("start hold: high load", "load ok, starts resumed")), "")
    return last == "start hold: high load"

def quota_closed(lane, conf_lane):
    """True while the lane's own quota gate keeps the runner from starting work on it (paid halt, plan used up, Devin/Go/Haiku meter)."""
    try:
        R = hooks.run
        return bool(R.paid_halted(lane) or R.used_up(conf_lane, lane) or (lane == "devin" and not R.devin_ok())
                    or (R.go_plan_lane(lane) and not R.go_ok()) or (lane == "haiku" and R.claude_meter() >= 98))
    except Exception: return False

def host_hold_line(conf, root, queued, run=None):
    """'held: host load L, boxes B busy, ...': what the waiting briefs wait for during a host hold, else ''."""
    try:
        if not host_held(root): return ""
        R = hooks.run; lanes_conf = conf.get("lanes", {}); lanes = sorted(k for k, v in lanes_conf.items() if v.get("tool") == "opencode")
        live = lambda name: f.read_text().strip() if (f := root / "live" / name).is_file() else ""
        busy, ssh = live("a37_busy"), sum(1 for l in live("ssh_dids").splitlines() if l.strip())
        if ssh:
            m = re.fullmatch(r"(\d+)(/.*)?", busy)
            busy = f"{int(m[1]) + ssh}{m[2] or '/?'}" if m else str(ssh)
        base = f"held: host load {os.getloadavg()[0]:.0f}, boxes {busy or '?'} busy"
        if run is None: run = running_by_lane(conf, root)
        total, running = int((conf.get("schedule") or {}).get("total") or 0), sum(run.values())
        if total and running >= total: return f"{base}, swarm full {running}/{total}"
        caps = {k: v.get("cap") or 0 for k, v in lanes_conf.items() if (v.get("cap") or 0) > 0}
        if caps and all(run.get(k, 0) >= cap for k, cap in caps.items()): return f"{base}, lanes full"
        host, box, tops = 0, 0, {"": ""}
        for p in (root / "queue").glob("*.md"):
            try:
                h, body = header(p.read_text(errors="replace"))
                if h.get("session"): continue
                want, cwd, opts = h.get("lane", "any").strip(), h.get("cwd", ""), _brief.options(h)
                if cwd not in tops: tops[cwd] = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()
                top = tops[cwd]; blocked = "" if p.name.startswith("rv") else R.queued_block(p, root)
                if blocked and not blocked.startswith("hold"): continue   # a repo cap or an overlap holds it, not a box; take() caps no review
                cands = [want] if want in lanes_conf else lanes
                room = [c for c in cands if c not in lanes_conf or lanes_conf[c].get("cap") is None or run.get(c, 0) < (lanes_conf[c].get("cap") or 0)]
                if not room: continue
                if top and not R.host_only(p.stem, opts, cwd, body): box += 1
                else: host += 1
            except Exception: continue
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

def queue_waits_line(root=None):
    """One line naming what the queue waits on (lane caps, host load, repo limits) from the runner's skip-counter; '' when nothing waits."""
    try: log = (pathlib.Path(root or ROOT) / "OPS_LOOP.log").read_text(errors="replace").splitlines()
    except OSError: return ""
    m = {k: int(v) for k, v in re.findall(r"([a-z_]+)=(\d+)", next((l for l in reversed(log) if "tick skip-counter" in l), ""))}
    waits = [f"{m['starved_peers']} on lane caps"] if m.get("starved_peers") else []
    if host_held(root or ROOT): waits.append("host load")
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
    return _old_pins(root, R, now, lambda lane, v: run[lane] < (v.get("cap") or 0) and not routing.lane_held(holds, lane, v, time.time() if now is None else now) and not quota_closed(lane, v))

def parked_pins(conf=None, now=None, root=None):
    """Pins the runner never re-lanes (devin, pinned_only) on a cap-0 lane."""
    return _old_pins(pathlib.Path(root or ROOT), (conf or load()).get("lanes", {}), now, lambda lane, v: not v.get("cap") and (lane == "devin" or v.get("pinned_only")))

COVERAGE_WARNINGS_S = 3600

def status_coverage_warnings():
    """Coverage warnings for swarm status (cached up to an hour)."""
    return views.coverage_warnings(ROOT, hooks.telemetry, COVERAGE_WARNINGS_S)

def _queue_lane_counts(root):
    """Queued brief count per lane; a brief that vanishes between listing and read is skipped."""
    q = collections.Counter()
    for p in (root / "queue").glob("*.md"):
        try: q[header(p.read_text(errors="replace"))[0].get("lane", "any")] += 1
        except OSError: continue
    return q

def cmd_status(a):
    conf = load(); R = conf["lanes"]; ids = getattr(a, "ids", None)
    if getattr(a, "json", False) and not ids:
        print(json.dumps(sr.snapshot(ROOT, conf), indent=1)); return
    if ids:
        lr = hooks.land_ready; lr.ROOT = ROOT; rows = latest_rows_all()
        for tid in ids:
            c = rows.get(tid)
            if not c: print(f"{tid}: {queue_eta(tid) or 'no STATUS row'}"); continue
            show = [x if i != 3 or x != "no_work" else "NOWORK" for i, x in enumerate(c[:7])]
            print("\t".join(show) + f"\trv={lr.verdict('rv', tid) or '-'}\trv2={lr.verdict('rv2', tid) or '-'}")
        return
    full = getattr(a, "all", False)
    if (m := _mirror.line(ROOT)): print(m)
    q = _queue_lane_counts(ROOT)
    rows = list(status_rows(2, True)); run = running_by_lane(conf)
    print(f"queue {sum(q.values())} ({', '.join(f'{k} {v}' for k, v in q.most_common())})  load {open('/proc/loadavg').read().split()[0]}  up since {sh('systemctl', '--user', 'show', 'swarm.service', '-p', 'ActiveEnterTimestamp', '--timestamp=utc').split('=', 1)[-1]}")
    print(sr.saved_work_disk(ROOT))
    try: print("\n".join(l for l in (ROOT / "PULSE.md").read_text(errors="replace").splitlines() if l.startswith(("done but not landed", "-- weekly better?"))))   # pulse lines the status read needs
    except (OSError, StopIteration): pass
    for line in (host_hold_line(conf, ROOT, q, run), queue_waits_line(ROOT)):
        if line: print(line)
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
        bl, why = routing.boost_line(v), lane_why(lane, v, bounds=conf.get("bounds", {}).get(lane))
        print(f"{lane:9} {run[lane]}/{v['cap']:<6} {c['ok']:<3} {c['stop']:<4} {c['fail']:<4} {c['requeue']:<7} {(100 * c['ok'] // done if done else 0):>3}%" + ("  RED" if bad else "") + (f"  {bl}" if bl else "") + (f"  {why}" if why else ""))
    print(feed.status_line(R, ROOT)); print(fb.feedback_line(ROOT))
    if full:
        try:
            if _w := status_coverage_warnings():
                print(f"telemetry coverage: {len(_w)} lanes under 90% filled for model, thinking, fast or billing in 48 h (swarm sql \"SELECT * FROM v_coverage WHERE win='48h'\"): " + ", ".join(w.split("WARNING: ")[-1].split(" ")[0] for w in _w))
        except Exception: pass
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
    print(f"READY {len(ready)}: " + ", ".join(f"{r[1].removeprefix('lane/').removesuffix('-swarm')}({'nudged ' + str(int((time.time() - age(r[1])) / 3600)) + 'h ago' if r[1] in seen else 'not nudged'})" for r in ready[:8]))
    try: print(hooks.merge_train.status_line(ROOT, len(ready)))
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
    if full: print(f"outage rows 2 h: {sum(1 for r in rows if r[3] == 'outage')}; devin rate-limit waits 2 h: {sum(1 for r in rows if r[1] == 'devin' and r[3].startswith('rate'))}; graceful stop/requeue rows 2 h: {requeue}; resumed attempts (-cont starts) 2 h: {resumed_attempts(rows)}; restart kills 2 h: {len(ages)} ({sum(a >= 600 for a in ages)} over 10 min)")

ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,80}")
def id_err(tid):
    return "" if ID_RE.fullmatch(tid or "") and "--" not in tid else f"bad id {tid!r} must match ^[a-z0-9][a-z0-9._-]{{2,80}}$ with no '--'"
LANE_BRIEF_DEFAULT = {"hamster": 32000}

def briefs_line(days=7):
    """One status line: bounced/auto-fixed/split briefs over the last days."""
    return _history.briefs_line(ROOT, days)

BRIEF_FIX = views.BRIEF_FIX

def cmd_lint(a):
    f = pathlib.Path(a.file)
    if (e := id_err(f.stem)): sys.exit(e)
    try: text = f.read_text(); err = problems(text, f.stem)
    except (OSError, UnicodeDecodeError) as e: text, err = "", [str(e)]
    h, _ = header(text)
    if (lim := brief_limit(h.get("lane", "any"))) and len(text.encode()) > lim:
        print(f"warning: {len(text.encode())} bytes over {h.get('lane')} brief_max {lim}; add will splice/route/split it")
    if err:
        sys.exit("lint-brief failed:\n  " + "\n  ".join(err))
    print(f"ok {f.name}")
    for w in filter(None, [pin_warning(h), artifact_warning(text), _brief.deliverable_warning(text), _campaign.ask_warning(f.stem, h, text), *overlap_warnings(text, f.stem)]): print(w)

def cmd_add(a):
    if a.file:
        text = pathlib.Path(a.file).read_text(); tid = a.id or pathlib.Path(a.file).stem
        if tid == "stdin": tid += time.strftime("-%m%d%H%M%S")
    else:
        if not (a.repo and a.task): sys.exit("add: need FILE, or --repo R and --task T")
        text = f"cwd: {a.repo}\nlane: {a.lane}\n" + "".join(f"{k}: {v}\n" for k, v in (("where", a.where), ("run", a.run), ("model", a.model)) if v) + a.task.strip() + "\n"
        tid = a.id or (re.sub(r"[^a-z0-9]+", "-", a.task.lower())[:30].strip("-") or "task") + time.strftime("-%m%d%H%M")
    if (e := id_err(tid)): sys.exit(e)
    from swarm.core import claim as _claim
    try: text = _claim.normalize_text(text)
    except ValueError as e:
        why = brief_reason.named(str(e)); print(bounce(tid, [why], text), file=sys.stderr); sys.exit("add rejected:\n  " + why)
    text = brief_reason.repair_cwd(text, tid)
    if (pri := getattr(a, "priority", None)) is not None:
        try: pri = int(pri)
        except (TypeError, ValueError): sys.exit(f"add: --priority must be an integer, got {pri!r}")
        text = sr.with_priority(text, pri)
    if val := (getattr(a, "by", None) or "").strip():
        if not re.fullmatch(r"[\w.:-]+", val): sys.exit(f"add: --by {val!r} must match [A-Za-z0-9_.:-]+")
        text = sr.with_by(text, val)
    h, body = header(text)
    if not h.get("by"):
        asker = recipient.asker(text) or sr.current_session() or pane_session()
        if asker and re.fullmatch(r"[\w.:-]+", asker): text = sr.with_by(text, asker); h, body = header(text)
    if not (h.get("campaign") or "").strip() and (cid := _campaign.auto_campaign(tid, h, text)):
        text = _history.with_campaign(text, cid); h, body = header(text); print(f"fixed: campaign: {cid}")
    text = _derived.mark_derived(ROOT, tid, text, load())
    text, notes = brief_fix(text, tid)
    for n in notes:
        print("fixed: " + n)
        brief_note("split" if not text and n.startswith("oversized") else "auto-fixed", tid, n)
    if not text: print(f"queued numbered parts for {tid}"); return
    hits, unsafe = routing.privacy_scan(text), routing.privacy_unsafe(text)
    if unsafe:
        src_hits = routing.privacy_unsafe(pathlib.Path(a.file).read_text()) if a.file else []
        for ln, n in src_hits or unsafe: print(f"{a.file or tid}:{ln}: private {n} (value withheld)", file=sys.stderr)
        print("  fix: rewrite without the literal key/token; name the secret by path or env var", file=sys.stderr)
        sys.exit("add rejected: private literal key/token in the text; rewrite without it")
    if hits:
        text = routing.mark_private(text)
        for ln, n in dict.fromkeys(hits): print(f"private {a.file or tid}:{ln} {n} (value withheld)")
        if removed := sorted(k for k, v in load().get("lanes", {}).items() if v.get("privacy") != "any"):
            print(f"private marking removes public-only lanes: {', '.join(removed)}")
    text = brief_reason.repair_cwd(text, tid)
    if not sr.by_value(text) and (sess := sr.current_session()): text = sr.with_by(text, sess)
    h, body = header(text)
    for ln, line, why in brief_reason.findings(text):
        print(f"{a.file or tid}:{ln}: {line if not brief_reason._privacy_hit(line) else f'<private line {ln}>'}", file=sys.stderr)
        if fix := brief_reason.fix(why): print(f"  fix: {fix}", file=sys.stderr)
    err = problems(text, tid)
    if (held := _queue.id_holder(ROOT, tid))[0]: err.append(f"duplicate: id {tid} is already held in {held[0]} (cwd {held[1].get('cwd') or 'unknown'}, by {held[1].get('by') or 'unknown'}); use a new id")
    if why := _queue.review_id_collision(ROOT, tid, (h.get("cwd") or "").strip()): err.append(why)
    if tid.startswith(("rv-", "rv2-")):
        seen, shas = _history.review_verdict_shas(_history.status_file(ROOT), _reviews._cli_target(tid), tid.split("-")[0] if (_config.review_rule()[0] or _reviews.ADVERSARIAL_QUESTION in text) else "")
        sha = _brief.review_sha(text)
        if seen and (not sha or not shas or any(_brief.same_commit(sha, x) for x in shas)): err.append(f"review verdict already exists for {_reviews._cli_target(tid)}" + (f" at {shas[0]}" if shas else ""))
    if err: print(bounce(tid, err, text), file=sys.stderr); sys.exit("add rejected:\n  " + "\n  ".join(err))
    cwd0 = (h.get("cwd") or "").strip()
    if cwd0 and pathlib.Path(cwd0).is_dir():
        for w in _landing_state.input_file_warnings(cwd0, text): print(w)
    if tid.startswith("rv") and _claim.rv_no_diff(h.get("cwd", ""), body):
        print(f"rv {tid}: no diff against its base in {h['cwd']}; nothing to review, not queued"); return
    if twin := queued_twin(h.get("cwd", ""), body, tid): sys.exit(f"add rejected: same cwd and task text as queued/taken brief {twin}; not queued")
    if dup := dup_of(h.get("cwd", ""), body, ROOT): print(f"warning: same cwd and opening lines as {dup}; queue only if this is a new task")
    for w in (pin_warning(h), artifact_warning(text), _brief.deliverable_warning(text), _campaign.ask_warning(tid, h, text)):
        if w: print(w)
    if getattr(a, "replace", None):
        try: cmd_cancel(argparse.Namespace(id=a.replace, why=f"replaced by {tid}"))
        except SystemExit as e: print(f"warning: {a.replace} not stopped ({e}); queueing {tid} anyway")
    if tid.startswith(("rv", "rv2")) and _reviews._RETRY_ROUND.search(tid):
        sibs = _reviews.running_review_siblings(tid, cwd0 or "", ROOT)
        if sibs:
            sys.exit(f"add rejected: review still running: {', '.join(sibs[:3])}; one review per change, never paired")
    tmp = ROOT / "queue" / f".{tid}.tmp"; tmp.write_text(text); tmp.rename(ROOT / "queue" / f"{tid}.md")
    extra = queue_eta(tid)
    print(f"queued {tid} (lane {h.get('lane', 'any')}, {len(text)} bytes)" + (f"; {extra}" if extra else ""))
    print(recipient.wake_line(text))

def cmd_cancel(a):
    """Stop ID in any state (12-24): a queued brief drops, a running one is stopped."""
    tid = _id(a); why = re.sub(r"\s+", " ", a.why).strip()
    if id_err(tid) or not why: sys.exit("cancel: need a valid ID and --why TEXT")
    _queue.cancel(ROOT, tid, why, drop_queued=lambda i, w: cmd_drop(argparse.Namespace(id=i, why=w)), scope_name=lambda i: hooks.run.scope_name(i))

def cmd_drop(a):
    tid = _id(a); why = re.sub(r"\bmoved-to:", "superseded-by:", re.sub(r"\s+", " ", a.why).strip())
    if re.fullmatch(r"[\w.-]+", tid) is None or not why: sys.exit("drop: need a valid ID and --why TEXT")
    _d, _p, text = brief_lookup(tid, "queue", "done", "queue-parked", "taken")
    _queue.drop(ROOT, tid, why, header=header(text)[0] if text else {}, place_of=brief_place,
                db_path=lambda: hooks.telemetry.db_path(ROOT), tidy_reap=lambda *a, **k: hooks.ops_loop.tidy_reap(*a, **k),
                repos=_archive.configured_repos(ROOT) if "landed:" in why else ())

def spawn_state(tid):
    """State of an existing job id ('queued' | 'running' | 'done' | 'dropped' | its last STATUS word), else None."""
    place = brief_place(tid)
    if place in ("queue", "queue-parked"): return "queued"
    if place == "taken": return "running"
    d = ROOT / "done"
    c = latest_rows_all(0).get(tid)
    if c and c[3] == "dropped": return "dropped"
    if (d / f"{tid}.md").exists(): return "done"
    if any(d.glob(f"{tid}.dropped-*.md")): return "dropped"
    if c: return c[3] or "?"
    return None

def cmd_spawn(a):
    """crss-style NAME-first queue alias of add: spawn NAME FILE|- (or spawn NAME --repo R --task T).
    Existing NAME prints its state and exits 0; '-' reads the brief from stdin."""
    name = (getattr(a, "name", None) or "").strip()
    f = getattr(a, "file", None)
    tid = (getattr(a, "id", None) or name or "").strip()
    as_json = bool(getattr(a, "json", False))
    repo, task = getattr(a, "repo", None), getattr(a, "task", None)
    if not tid or id_err(tid): _fail(id_err(tid) or "spawn: need NAME FILE|-, or NAME --repo R --task T", 2)
    state = spawn_state(tid)
    if state is not None:
        if as_json: print(json.dumps({"name": tid, "id": tid, "state": state}))
        else: print(f"{tid} state: {state}")
        return
    if not f and not (repo and task):
        _fail(f"spawn {name}: need NAME FILE|-, or NAME --repo R --task T", 2)
    tmp = None
    if f == "-":
        fd, tmp = tempfile.mkstemp(prefix=f".spawn-{tid}-")
        with os.fdopen(fd, "w") as fh: fh.write(sys.stdin.read())
        f = tmp
    try:
        ns = argparse.Namespace(file=f, repo=repo, task=task, lane=getattr(a, "lane", "any"), where=getattr(a, "where", None),
                                run=getattr(a, "run", None), model=getattr(a, "model", None), id=tid, by=getattr(a, "by", None),
                                replace=getattr(a, "replace", None), priority=getattr(a, "priority", None))
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                cmd_add(ns)
        except SystemExit as e:
            code = e.code
            if isinstance(code, str) and code: print(code, file=sys.stderr)
            elif code not in (0, None): print(f"spawn {tid} failed", file=sys.stderr)
            raise SystemExit(2 if code not in (0, None) else 0)
        except (OSError, UnicodeDecodeError) as e:
            _fail(f"spawn {tid}: {e}", 2)
        if as_json:
            print(json.dumps({"name": tid, "id": tid, "state": "queued"}))
        else:
            print(buf.getvalue(), end="")
    finally:
        if tmp:
            try: os.unlink(tmp)
            except OSError: pass

def cmd_reap(a):
    """crss-style NAME-first drop alias: reap NAME --why TEXT over the existing drop handler."""
    name = (getattr(a, "name", None) or "").strip()
    as_json = bool(getattr(a, "json", False))
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            cmd_drop(argparse.Namespace(id=name, why=getattr(a, "why", None)))
    except SystemExit as e:
        code = e.code
        if isinstance(code, str) and code: print(code, file=sys.stderr)
        elif code not in (0, None): print(f"reap {name} failed", file=sys.stderr)
        raise SystemExit(0 if code in (0, None) else 2)
    if as_json:
        print(json.dumps({"name": name, "id": name, "state": "dropped"}))
    else:
        print(buf.getvalue(), end="")

def save_routing(mut):
    """Edit the config atomically through routing.save_routing (lock, validation, backup); reloads within 10 s: no restart."""
    return routing.save_routing(mut, ROUTING)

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
    valid = sorted(L.get(k, {}).get("trailer_by_model", {}))
    if not valid or m not in valid: _fail(f"model: only {k}=<{'|'.join(valid)}> (lanes: {', '.join(n for n, v in L.items() if v.get('trailer_by_model'))})", 2)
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

def cmd_land(a):
    as_json = bool(getattr(a, "json", False))
    tid = getattr(a, "id", None)
    if tid:
        lr = hooks.land_ready; tid = tid.removesuffix(".md"); w = ROOT / "work" / tid
        if not (w / ".git").exists():
            for d in ("taken", "queue", "done"):
                _d, _p, h = brief_header(tid, d)
                if h.get("worktree"): w = ROOT / "work" / h["worktree"]; break
        if not (w / ".git").exists(): _fail(f"land: no worktree work/{tid} to diff", 2)
        br = lr.git(str(w), "rev-parse", "--abbrev-ref", "HEAD")
        if not br: _fail(f"land: worktree {w} is not on a branch", 2)
        common = lr.git(str(w), "rev-parse", "--path-format=absolute", "--git-common-dir")
        repo = str(pathlib.Path(common).parent) if common else ""
        base = lr.base_of(repo) if repo else "HEAD"
        diff = lr.git(str(w), "diff", "--stat", f"{base}..{br}") or "(no changes)"
        if not as_json: print(f"{tid}: {br} vs {base}\n" + diff)
        if getattr(a, "dry", False):
            if as_json: print(json.dumps({"id": tid, "branch": br, "base": base, "state": "dry", "diff": diff}))
            return
    out = subprocess.run([sys.executable, str(tool("land_ready.py", ROOT))], capture_output=True, text=True).stdout
    ready_write(ROOT, out)
    nready = sum(1 for l in out.splitlines() if l.endswith("READY") or "\tREADY\t" in l)
    if as_json: print(json.dumps({"state": "ok", "ready": nready, "rows": len(out.splitlines()), **({"id": tid} if tid else {})}))
    else: print(f"LAND_READY: {nready} READY of {len(out.splitlines())} branches")

def cmd_nudge(a):
    as_json = bool(getattr(a, "json", False))
    tid = getattr(a, "id", None)
    if not tid:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf): hooks.nudge.main()
        if as_json: print(json.dumps({"state": "ok", "action": "nudge"}))
        else: print("nudge sent (stale READY branches, one line per owner)")
        return
    text = _txt(a)
    if not text: _fail("nudge: ID then TEXT (a follow-up to a running or finished job, sent to its submitter)", 2)
    dp = hooks.done_push; base = _history.CHAIN_RE.sub("", tid)
    sub = _config.successor(dp.submitter_of(tid, base, dp.brief_text_of(tid) or dp.brief_text_of(base)))
    if not sub or sub in ("rv", "unknown", "-"): _fail(f"nudge: no submitter mailbox recorded for {tid}", 2)
    r = recipient.run_notice([hooks.nudge.CRSS, "send", sub, f"swarm follow-up on job {tid} (branch lane/{base}-swarm): {text}"], strict=True, capture_output=True, text=True)
    if r.returncode != 0: _fail(f"nudge refused by crss send (rc={r.returncode}): {(r.stdout + r.stderr).strip()[:200]}", 2)
    if as_json: print(json.dumps({"state": "sent", "id": tid, "to": sub}))
    else: print(f"nudge {sub}: follow-up sent on {tid}")

def cmd_flag(a):
    f = ROOT / "DRAIN"
    f.write_text("manual\n") if a.cmd == "drain" else f.unlink(missing_ok=True)
    print(f"drain on: no new starts, running jobs finish; ends with `swarm resume`, or by itself after {MANUAL_DRAIN_S // 3600} h" if a.cmd == "drain" else "drain off")

def cmd_doctor(a):
    """One real call per lane, one at a time, 3 s apart; prints ok or the exact error tail."""
    as_json = bool(getattr(a, "json", False))
    L = load()["lanes"]; d = str(_config.site_path("doctor_cache")); q = "Reply with the single word OK."
    lanes = a.lanes or [k for k, v in L.items() if v["cap"]]
    unknown = [x for x in lanes if x not in L]
    if unknown: _fail(f"doctor: unknown lane {unknown[0]}", 2)
    results, bad = [], False
    for lane in lanes:
        v = L[lane]
        cmd = {"opencode": ["opencode", *agent37.opencode_args(v["model"]), "--dir", d, q], "devin": ["devin", "--model", v["model"], "--respect-workspace-trust", "false", "--permission-mode", "dangerous", "-p", "--", q],
               "claude": ["claude", "-p", "--model", v["model"], q], "grok": ["grok", "-p", q, "--cwd", d, "--always-approve", "--no-subagents"], "codex": ["codex-slot", "exec", "-m", v.get("model", ""), "-c", "service_tier=priority", "--sandbox", "read-only", "--skip-git-repo-check", "-C", d, "--", q], "subq": ["subq", "--timeout", "60", q],
               "hamster": [sys.executable, str(tool("swarm", ROOT)), "hamster", "--limit", "100", q]}[v["tool"]]
        env = None
        if "key" in v:
            env = dict(os.environ, **hooks.run.pool_env(v)); env.pop("OPENCODE_API_KEY", None)
        t = time.time()
        try: r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, env=env); out, rc = (r.stdout + r.stderr).strip(), r.returncode
        except subprocess.TimeoutExpired: out, rc = "timeout 120 s", 124
        ok = rc == 0 and bool(out); bad = bad or not ok
        results.append({"lane": lane, "ok": ok, "rc": rc, "seconds": round(time.time() - t), "output": re.sub(r"\s+", " ", out[-300:]) if not ok else out})
        if not as_json: print(f"{lane:9} {'ok' if ok else 'FAIL rc=' + str(rc)} {time.time() - t:.0f}s" + ("" if ok else "  " + re.sub(r"\s+", " ", out[-300:])))
        time.sleep(3)
    if as_json: print(json.dumps({"lanes": results, "ok": not bad}))
    if bad: raise SystemExit(1)

def lane_rate(rows, lane):
    """(success, done) in the window using the shared success definition; restart kills (rc=-9/-15) and requeues are not the lane's fault."""
    status_success = hooks.telemetry.status_success
    rs = [r for r in _history.once_per_run(rows) if r[1] == lane and r[2] != "-" and (r[3] in ("ok", "reviewed", "noop", "no_work") or r[3].startswith("fail")) and not re.search(r"rc=-(9|15)\b", r[3])]
    return sum(1 for r in rs if status_success(r)), len(rs)

def cmd_search(a):
    media.search(a.query)

def cmd_costbench(_): _operator.costbench(ROOT, tokens.run_summary)
def cmd_flyrouter_guard(_): probe.flyrouter_guard()

def cmd_fw_meter(a):
    sys.exit(probe.fw_meter(["--root", a.root] if a.root else []))

def cmd_a37_watch(a):
    offload.a37_watch()

def cmd_tidy(a):
    as_json = bool(getattr(a, "json", False))
    summary = hooks.ops_loop.tidy({}, dry=a.dry_run)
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

def cmd_groom(a):
    """Groom the queue: drop dead/dedup, batch rb, merge fill kinds, park stale chains; --dry-run only prints rows."""
    print(hooks.ops_loop.groom({}, dry=a.dry_run))
    if a.dry_run:
        f = ROOT / "out" / "groom-dry.tsv"
        if f.exists():
            for row in f.read_text().splitlines()[1:]:
                c = row.split("\t", 2)
                if len(c) >= 2: print(f"{c[0]}\t{c[1]}\t{c[2] if len(c) > 2 else ''}")

def _script(name, *args):
    """A maintenance pass that still lives in a flat script, run as its own process so it keeps its guards and locks."""
    raise SystemExit(subprocess.run([sys.executable, str(tool(name, ROOT)), *args]).returncode)

def cmd_train(a):
    """The landing pass (swarm-train.service)."""
    _script("ops_loop.py", "--train", *(["--dry"] if a.dry else []))

def cmd_tune(a):
    """The lane cap pass (swarm-tune.service)."""
    _script("ops_loop.py", "--tune", *(["--dry"] if a.dry else []))

def cmd_hamster_feed(a):
    """Queue review briefs for the hamster lane (hamster-feed.service)."""
    hamster_feed(ROOT)

def cmd_queue_unmerge(a):
    """Undo a groom batch/fill merge from queue-merged/INDEX.tsv; refuses once the batch is taken."""
    res = _landing_batch.unmerge(ROOT, a.id); print(res)
    if not res.startswith("unmerged "): sys.exit(1)

def cmd_deploy(a):
    _release.main(a, config_path=routing.PATH)

def cmd_tick(a):
    """Every 30 min (swarm-tick.timer): land and nudge READY, write STATUS_NOW.md, post to the bus only for a growing STUCK list."""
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
    if d.exists() and not waiting and time.time() - d.stat().st_mtime > (300 if ours else MANUAL_DRAIN_S) and not (restart_waits(drain_since()) if ours else any((ROOT / "taken").glob("*.md"))): d.unlink(); print("stale DRAIN cleared")
    try: lr_old = time.time() - ready_path(ROOT).stat().st_mtime > 2700
    except OSError: lr_old = True
    if lr_old: cmd_land(a)
    cmd_nudge(a); mirror.tick_sync(ROOT, tool("box/mirror_sync.py", ROOT))
    stuck = len((ROOT / "STUCK.md").read_text().strip().splitlines()) if (ROOT / "STUCK.md").exists() else 0
    if stuck > st["stuck"]:
        bus = _config.site_path("bus")
        if bus: recipient.run_notice(["python3", str(bus), "post", "--idempotency-key", f"swarm-stuck-{stuck}", "--sender", "swarm-tick", "--recipient", recipient.bus_recipient(_config.site("launcher")), "--kind", "report", "--summary", f"swarm: STUCK list now {stuck} (was {st['stuck']}); see swarm/STUCK.md"], strict=True, cwd=bus.parents[1], capture_output=True)
        st["stuck"] = stuck
    tmp = ROOT / f".tick.json.{os.getpid()}.tmp"; tmp.write_text(json.dumps(st)); os.replace(tmp, ROOT / "tick.json")
    b = io.StringIO()
    with contextlib.redirect_stdout(b): cmd_status(a)
    (ROOT / "STATUS_NOW.md").write_text(b.getvalue()); print(b.getvalue(), end="", flush=True)
    subprocess.run([sys.executable, str(tool("ops_loop.py", ROOT))])

def cmd_notify(a):
    """Manage notify.json watches for ops_loop landed_notify."""
    changed = _notify.watch_command(notify_load(), a.action, getattr(a, "prefix", ""), getattr(a, "to", None),
                                    getattr(a, "sender", None), as_json=getattr(a, "json", False))
    if changed: notify_save(changed)

def cmd_pulse(a):
    """One-screen swarm picture from the telemetry DB, meters, provider_costs and newest QUOTA_CHROME report."""
    args = ["--json"] if getattr(a, "json", False) else []
    if getattr(a, "lane", None): args += ["--lane", a.lane]
    if getattr(a, "hours", None): args += ["--hours", str(a.hours)]
    pulse.main(args)

def cmd_tokens(a):
    args = ["--no-transcripts"] if a.no_transcripts else []
    for name in ("db", "out", "today", "days"):
        if getattr(a, name): args += [f"--{name}", getattr(a, name)]
    tokens.main(args)

def cmd_digest(a):
    """Write the zero-token daily swarm digest and refresh PULSE.md for the operator menu."""
    ops_loop = hooks.ops_loop
    text = ops_loop.write_daily_digest()
    if getattr(a, "print_out", False):
        print(text)
    else:
        print(f"wrote DIGEST.md, PULSE.md and reports/DIGEST_{time.strftime('%F', time.gmtime())}.md")

def cmd_sql(a):
    """Read-only SELECT on the telemetry DB (jobs, lands, lane_hist, views v_provider, v_speed, v_cost, v_plan_use, v_failures, v_coverage, lane_day, lane_model_day, lane_hour); tab-separated with a header."""
    views.sql_view(hooks.telemetry, "sql", a.query, as_json=getattr(a, "json", False))

def cmd_study(a):
    """The token-usage study and rework per UTC day, then the north star per operator-zone day (tokens per landed job, n, coverage)."""
    d = getattr(a, "days", 7) or 7; views.study_view(hooks.telemetry, d); print("\n".join([*reports.north_star_lines(days=d, tele=hooks.telemetry), reports.rework_line(d)]))

def cmd_telemetry(a):
    """swarm telemetry backfill [--dry-run] | swarm telemetry export --hours 48 [--out FILE]: fill old rows; public JSON export."""
    telemetry = hooks.telemetry
    if getattr(a, "action", None) == "export":
        try: data = telemetry.export(hours=getattr(a, "hours", 48) or 48, out=getattr(a, "out", None), root=a.root, db=a.db)
        except Exception as e: sys.exit(f"swarm telemetry export: {type(e).__name__}: {e}")
        if not getattr(a, "out", None): print(json.dumps(data, indent=2))
        return
    rep = telemetry.backfill(dry=a.dry_run, root=a.root, db=a.db)
    for c, (before, after) in rep.pop("nulls").items(): print(f"{c}\t{before}\t{after}")
    print(" ".join(f"{k}={v}" for k, v in rep.items()))

def cmd_ab(a):
    """On vs off for one lane lever over the last 24 h (settings_summary): swarm ab deepseek boost|speed|variant|model|surge (lane any = all lanes)."""
    views.ab_view(hooks.telemetry, a.lane, a.lever, as_json=getattr(a, "json", False))

def cmd_stats(a):
    """The article numbers as one JSON object, read-only, for the MCP server: settings_summary rows (provider/lane, model and each lever) plus `results`, every finished attempt split complete / waiting / replaced / not done. swarm stats [--window 7d] [--lane L] [--lever X]."""
    print(scorecard.merged_rate()) if a.merged else views.stats_view(hooks.telemetry, scorecard.SUMCOLS, a.window, a.lane, a.lever)

def cmd_fails(a):
    """Recent failures from the telemetry DB with cause, blame, detail and brief_head; filters --submitter and --cause."""
    views.fails_view(hooks.telemetry, ROOT, a.submitter, a.cause, getattr(a, "limit", 30), as_json=getattr(a, "json", False))

def cmd_bench(a):
    """Daily per-lane bench and charts from the telemetry views (lane_day), windowed rows only: swarm bench [--days 7] [--lane L] [--out DIR writes LANE_BENCH.md/.tsv and TOKEN_STUDY.md]."""
    d = getattr(a, "days", 7) or 7
    if getattr(a, "out", None):
        md, tsv = _bench.bench_write(hooks.telemetry, a.out, d); study = _bench.study_write(hooks.telemetry, a.out, d)
        print(f"wrote {md}, {tsv} and {study}"); return
    _bench.bench_view(hooks.telemetry, d, getattr(a, "lane", None), as_json=getattr(a, "json", False))

OPTIONAL = re.compile(r"(?:" + "|".join(sorted(_config.OPTIONAL_KEYS)) + r"):")

def cmd_wait(a):
    ids = list(getattr(a, "ids", []) or [])
    if not ids: sys.exit("wait: need ID...")
    for tid in ids:
        if not known_job(tid): sys.exit(f"wait: no job {tid}")
    if getattr(a, "on_done", False):
        return _notify.register_on_done(ROOT, ids, sr.current_session(), brief_place, recipient.resolve)
    _notify.wait_jobs(ROOT, ids, place_of=brief_place, session_of=session_of, crss=CRSS,
                      timeout=getattr(a, "timeout", None), as_json=getattr(a, "json", False))

def cmd_send(a):
    """swarm send ID TEXT: paste a follow-up into a `session: NAME` job; batch jobs get the add hint."""
    tid = _id(a); text = _txt(a)
    if not text: sys.exit("send: need ID then TEXT")
    name = session_of(tid)
    if not name:
        sys.exit(f"send: {tid} is a batch job; use `swarm add` to queue a follow-up brief (only session: NAME jobs take send)")
    raise SystemExit(recipient.run_notice([CRSS, "send", name, text], strict=True).returncode)

def cmd_peek(a):
    tid, n = _id(a), getattr(a, "lines", None) or 30
    name = session_of(tid)
    if name and brief_place(tid) != "queue": raise SystemExit(subprocess.run([CRSS, "peek", name, str(n)]).returncode)
    place = brief_place(tid) or ("done" if (ROOT / "done" / f"{tid}.md").exists() else None)
    lane = brief_header(tid)[2].get("lane") or None
    if not lane:
        c = latest_rows_all().get(tid); lane = c[1] if c else None
    log = ROOT / "out" / f"{tid}.{lane}.log"
    if not log.exists():
        cands = sorted((ROOT / "out").glob(f"{tid}.*.log")) if (ROOT / "out").exists() else []
        log = cands[0] if cands else None
    if log is None or not log.exists(): sys.exit(f"peek: no output log for {tid}")
    print(f"{tid} ({'running' if place == 'taken' else 'queued' if place == 'queue' else 'done'}, lane {lane}) {log.name}")
    for l in [l for l in log.read_text(errors="replace").splitlines() if l.strip()][-n:]: print(l)

def cmd_queue(a):
    """Queued-brief counts grouped by raw by header, extracted owner, repo and lane."""
    views.queue_counts(ROOT, _repo_key)

def cmd_unlanded(_): unlanded.print_rows(ROOT)

def cmd_ls(a):
    out = views.job_list(ROOT)
    if getattr(a, "json", False): print(json.dumps(out))
    else:
        print("\t".join(["id", "lane", "state", "wait", "run"]))
        for e in out: print("\t".join(str(e[k]) for k in ("id", "lane", "state", "wait", "run")))

def cmd_show(a):
    tid = _id(a); _d, bp, h = brief_header(tid)
    views.job_show(ROOT, tid, brief_place(tid), bp, h, lambda qp, root: hooks.run.queued_block(qp, root))

def cmd_edit(a):
    tid = _id(a); p = ROOT / "queue" / f"{tid}.md"
    if not p.exists():
        place = brief_place(tid)
        sys.exit(f"edit: {tid} is {place or 'not queued'} (queued briefs only)")
    editor = os.environ.get("EDITOR") or "vi"
    r = subprocess.run([editor, str(p)])
    if r.returncode != 0: sys.exit(f"edit: editor exited {r.returncode}")
    err = problems(p.read_text(errors="replace"), tid)
    if err: sys.exit("edit: re-lint failed:\n  " + "\n  ".join(err))
    print(f"edited {tid} in place, lint ok")

def cmd_bump(a):
    tid = _id(a); p = ROOT / "queue" / f"{tid}.md"
    if not p.exists(): sys.exit(f"bump: {tid} is {brief_place(tid) or 'not queued'} (queued briefs only)")
    lines = p.read_text().splitlines(); cur, j, n = None, len(lines), getattr(a, "n", None)
    for i in range(2, len(lines)):
        if not OPTIONAL.match(lines[i]): j = i; break
        if m := re.match(r"pri(ority)?:[ \t]*([+-]?\d+)[ \t]*$", lines[i]): cur = int(m[2])
    if n is None: n = (cur or 5) + 1
    try: n = int(n)
    except (TypeError, ValueError): sys.exit(f"bump: N must be an integer, got {n!r}")
    block = lines[2:j]
    if not any(re.match(r"pri(ority)?:", l) for l in block): block = [f"pri: {n}", *block]
    p.write_text("\n".join(lines[:2] + [f"pri: {n}" if re.match(r"pri(ority)?:", l) else l for l in block] + lines[j:]) + "\n")
    print(f"bumped {tid} pri: {n} (higher first, ties by age)")

def cmd_drops(a):
    """Class dropped.tsv rows: counts first, then LOST rows; --all includes the rest."""
    drops = hooks.ops_loop.drops_audit
    days = getattr(a, "days", 7)
    ops = _landing_state.json_read(ROOT / "ops_state.json", {})   # the hourly tick keeps its landed answers here: only new tips cost git calls
    rows = drops.classify_dropped(ROOT, days=days, cache=dict(ops.get("drops_landed") or {}) if isinstance(ops, dict) else None)
    actions = None
    if getattr(a, "requeue", False):
        old = drops.scan(ROOT, days)
        actions = drops.action_lines(drops.requeue_needs(old, ROOT, dry=getattr(a, "dry_run", False)))
    print(drops.render_dropped(rows, all_rows=getattr(a, "all", False), actions=actions), end="")

def cmd_landed_verify(a):
    """Audit the landed ledger against landed_proof; dry by default, --apply removes and requeues false rows."""
    root = pathlib.Path(a.root).expanduser().resolve() if getattr(a, "root", None) else ROOT
    print(_archive.render(_archive.scan(root, hooks.telemetry.db_path(root), apply=a.apply)), end="")

def cmd_campaign(a):
    """Campaign view: report, landing plan (--plan) or reconcile (--reconcile) for briefs with campaign: ID (or an ASKS row id)."""
    cid = a.id.strip()
    if not cid: sys.exit("campaign: need an ID")
    if getattr(a, "plan", False):
        tests = {}
        try:
            tests = (load().get("landing") or {}).get("tests") or {}
        except Exception:
            pass
        camp.plan(cid, root=ROOT, asks=pathlib.Path(ROOT).parent / "ASKS.md", tests=tests)
    elif getattr(a, "reconcile", False):
        camp.reconcile(cid, root=ROOT, asks=pathlib.Path(ROOT).parent / "ASKS.md")
    else:
        camp.report(cid, root=ROOT, asks=pathlib.Path(ROOT).parent / "ASKS.md")

def cmd_research(a):
    """Persistent research track: ledger, solution-only relay/AFnF arm/referee briefs, scores and back-off."""
    print(_research.cli(a, root=ROOT), end="" if getattr(a, "out", None) or getattr(a, "out_dir", None) else "\n")

def cmd_feedback(a):
    """File swarm feedback into FEEDBACK.tsv, close KEY with evidence, or list open and dropped rows."""
    raw = a.text; args = list(raw) if isinstance(raw, (list, tuple)) else ([raw] if raw else [])
    if args and args[0] == "close":
        if len(args) != 2: sys.exit("feedback close: needed KEY")
        try: row = fb.fb_close_row(ROOT, args[1], sha=getattr(a, "sha", None), stale_reason=getattr(a, "stale_reason", None))
        except (KeyError, ValueError) as exc: sys.exit(f"feedback close: {exc}")
        print(f"fb-{row[0]} {row[4]}" + (f" merge {row[10]}" if row[4] == "landed" else f": {row[9]}")); return
    text = sys.stdin.read() if (args and args[0] == "-") else (" ".join(args) if args else "")
    words = text.lower().split()
    if words in (["list"], ["ls"]): args = []   # `swarm feedback list` lists rows; never files "list" as feedback text, however it is spelled (fb-38b62b)
    if words[:1] == ["show"] and len(words) == 2:
        row = next((r for r in fb.read_rows(ROOT) if r[0] == words[1].removeprefix("fb-")), None)
        print("\t".join(row) if row else f"feedback show: no row {words[1]}"); sys.exit(0 if row else 1)
    if not args:
        rows = fb.read_rows(ROOT)
        for r in rows:
            if r[4] not in fb.TERMINAL: print("\t".join(r[:6] + [r[7], r[8][:60]]))
        dropped = [r for r in rows if r[4] == "dropped"]
        for r in dropped: print("\t".join(r[:6] + [r[7], "reason: " + (r[9] or "-")]))
        landed = [r for r in rows if r[4] == "landed" and r[6] and (d := fb.age_days(r[6])) is not None and d <= 7]
        if getattr(a, "from_name", None):
            landed = [r for r in landed if getattr(a, "from_name", None) in r[2].split(", ")]
        for r in landed: print(f"fb-{r[0]}\t{r[2]}\t{r[10]}")
        print(f"open {len(fb.fb_open_rows(ROOT))}, dropped {len(dropped)}"); return
    if len(words) < 2: sys.exit("feedback: empty note" if not words else f"feedback: {text.strip()!r} is no command and too short for a note; nothing filed")
    key, folded = fb.fb_file(text, a.kind, a.from_name or fb.fb_from(), root=ROOT)
    print(f"fb-{key} filed" + (" folded n+1" if folded else ""))

def cmd_news(a=None):
    """Print the newest 10 SWARM_NEWS.md entries."""
    print(sr.news_display(ROOT) or "swarm news: no entries")

def cmd_ask(a):
    """swarm ask: one read-only prompt on the first healthy lane of a class; never writes to a repo."""
    cls, R = a.lane, load(); order = R.get("kinds", {}).get(cls) or []
    if not getattr(a, "public", False):
        order = [k for k in order if (R["lanes"].get(k) or {}).get("privacy", "any") == "any"]
    if not order: sys.exit(f"ask: no {cls} lanes configured")
    src = a.prompt_file
    try: prompt = sys.stdin.read() if src == "-" else pathlib.Path(src).read_text()
    except OSError as e: sys.exit(f"ask: cannot read {src}: {e}")
    if not prompt.strip(): sys.exit("ask: empty prompt")
    hits, unsafe = routing.privacy_scan(prompt), routing.privacy_unsafe(prompt)
    if unsafe:
        for ln, n in unsafe: print(f"ask {src}:{ln}: private {n} (value withheld)", file=sys.stderr)
        sys.exit("ask refused: private literal key/token in the prompt; rewrite without it (name the secret by path or env var)")
    if hits:
        for ln, n in hits: print(f"ask {src}:{ln}: private {n} (value withheld)")
        if getattr(a, "public", False):
            ln, n = hits[0]
            sys.exit(f"ask refused: --public with private data line {ln} ({n}); drop the private marker or run without --public")
    max_lines = max(1, int(a.max_lines if a.max_lines is not None else 40))
    wait_s = max(0, int(a.timeout if a.timeout is not None else 60))
    scratch = tempfile.mkdtemp(prefix="swarm-ask-")
    try:
        runmod, lane, deadline = hooks.run, None, time.time() + wait_s
        while True:
            held = feed.holds(ROOT, time.time())
            lane = next((k for k in order if ask_lane_free(k, runmod, held, time.time())), None)
            if lane or time.time() >= deadline: break
            time.sleep(5)
        if not lane:
            tid = ask_queue_fallback(prompt)
            print(f"queued {tid} (lane any, {len(prompt)} bytes); do not poll, its completion wakes you (bus line + crss send when live)"); return
        out, errout, rc, errmsg = ask_run_lane(lane, prompt, scratch)
        if errmsg: sys.exit(errmsg)
        answer = out.strip()
        if rc != 0 or not answer:
            tail = re.sub(r"\s+", " ", (errout or out or "")[-400:])
            sys.exit(f"ask {lane} rc={rc} {tail}" if tail else f"ask {lane} rc={rc} empty reply")
        tokens = ask_usage_tokens(out + errout); cost = ask_cost_usd(out + errout, lane, tokens)
        print("\n".join(answer.splitlines()[:max_lines])); print(f"lane={lane} tokens={tokens} cost={cost:.6f}")
    finally: shutil.rmtree(scratch, ignore_errors=True)

ACTS = {"a37-watch", "add", "ask", "caps", "cancel", "costbench", "doctor", "flyrouter-guard", "fw-meter", "groom", "hamster-feed", "landed-verify", "meter", "model", "nudge", "reap", "restart", "run", "send", "spawn", "tick", "tidy", "train", "tune"}

READS = {"search", "lint-brief", "sql", "ab", "stats", "fails", "study", "news", "wait", "peek", "queue", "ls", "show", "bench"}

def acts(a):
    """True when this command line changes something a copy of the code must leave alone: anything outside its own state
    directory, and everything but a read when that directory (SWARM_ROOT) belongs to an installed swarm."""
    if (ROOT / "current").exists() and a.cmd not in READS and not getattr(a, "dry_run", False) and not getattr(a, "dry", False): return True
    return {"caps": lambda: bool(a.pairs), "wait": lambda: a.on_done, "deploy": lambda: (CODE / ".git").is_file(),
            "landed-verify": lambda: a.apply, "drops": lambda: a.requeue and not a.dry_run}.get(a.cmd, lambda: a.cmd in ACTS and not getattr(a, "dry_run", False))()

def main():
    if exe := PASSTHROUGH.get(sys.argv[1] if len(sys.argv) > 1 else ""):
        os.execvpe(exe, [exe, *sys.argv[1:]], os.environ)
    if sys.argv[1:2] == ["hamster"]:   # its own flags come before the brief, which argparse cannot pass through
        sys.exit(hamster.main(sys.argv[2:]))
    try:
        try:
            _main()
        finally:
            sys.stdout.flush()
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        raise SystemExit(0)

def _arg(p, spec):
    if isinstance(spec, str):
        if spec.startswith("--") and spec.endswith("!"): p.add_argument(spec[:-1], action="store_true")
        elif not spec.startswith("-") and spec[-1] in "*+?": p.add_argument(spec[:-1], nargs=spec[-1])
        else: p.add_argument(spec)
    else:
        name, kw = spec; p.add_argument(name, **kw)

FLAG = lambda **kw: {"action": "store_true", **kw}
INT = lambda d, **kw: {"type": int, "default": d, **kw}

def cmd_run(_):
    """The queue runner; the `swarm` script replaces this with its own, which wires the flat helpers."""
    hooks.run.main()

COMMANDS = [
    ("run", "the queue runner in the foreground (what swarm.service starts)", cmd_run, ()),
    ("status", "the hourly read: queue, lanes vs caps, ok/fail 2 h, READY, STUCK; with ID: that job's row plus its rv verdict; --json: machine-readable snapshot (STATUS_NOW.json)", cmd_status,
     ("ids*", "--json!", ("--all", FLAG(help="full detail; the default read is short")))),
    ("costbench", "read provider usage and balances into provider_costs.tsv and SPEED.tsv (hourly)", cmd_costbench, ()),
    ("pulse now", "one-screen swarm picture (alias: now); --json | --lane X | --hours N", cmd_pulse,
     ("--json!", "--lane", ("--hours", INT(24)))),
    ("quota-pulse", "quota pulse: each lane's windows, used %%, target, next reset and meter age", cmd_quota_pulse, ()),
    ("digest", "write DIGEST.md and PULSE.md for the operator menu (zero model tokens); --print outputs the digest", cmd_digest,
     (("--print", {"dest": "print_out", "action": "store_true"}),)),
    ("tokens", "write the token and quota report (timer duty): swarm tokens --out FILE [--today D] [--days N] [--no-transcripts] [--db F]", cmd_tokens,
     ("--db", "--out", "--today", "--days", "--no-transcripts!")),
    ("meter", "operator meter update: swarm meter LANE reset | used=NN", cmd_meter, ("lane", "action")),
    ("add", "validate and queue a brief", cmd_add,
     ("file?", "--repo", "--task", ("--lane", {"default": "any"}), "--where", "--run", "--model", "--id", "--by",
      ("--priority", {"type": int, "help": "priority: INT (default 5, higher first)"}),
      ("--replace", {"help": "lint FILE, cancel job ID, then queue FILE (nothing changes when the lint fails)"})),
      {"epilog": TEMPLATE, "formatter_class": argparse.RawDescriptionHelpFormatter}),
    ("spawn", "queue a brief NAME-first, crss-style alias of add: spawn NAME FILE|- (or NAME --repo R --task T); existing NAME prints its state, exit 0", cmd_spawn,
     ("name", "file?", "--repo", "--task", ("--lane", {"default": "any"}), "--where", "--run", "--model", "--id", "--by", "--json!",
      ("--priority", {"type": int, "help": "priority: INT (default 5, higher first)"}),
      ("--replace", {"help": "lint FILE, cancel job ID, then queue FILE (nothing changes when the lint fails)"})),
      {"epilog": TEMPLATE, "formatter_class": argparse.RawDescriptionHelpFormatter}),
    ("lint-brief", "check a brief file before dropping it (exit 1 + reason)", cmd_lint, ("file",)),
    ("cancel", "stop a job in any state (queued, running, on a box) and finish it without a requeue", cmd_cancel, ("id", ("--why", {"required": True}))),
    ("drop", "move a queued brief to done/ and write a dropped STATUS row", cmd_drop,
     ("id", ("--why", {"required": True, "help": "dup-of:<id|branch>, landed:<sha>, superseded-by:<id|branch> (or moved-to:<id>), 'operator: <reason>', 'void: <reason>' or rejected:<wrong|incomplete|tests-fail|off-brief|bloat|bad-brief>"}))),
    ("reap", "drop a queued brief NAME-first, crss-style alias of drop: reap NAME --why TEXT [--json]", cmd_reap, ("name", ("--why", {"required": True}), "--json!")),
    ("land", "refresh the land-ready list; `swarm land ID --dry` shows the diff stat that would merge", cmd_land, ("id?", "--dry!", "--json!")),
    ("nudge", "tell owners about stale READY branches (crss send); `swarm nudge ID TEXT` follows up a job with its submitter", cmd_nudge, ("id?", "text*", "--json!")),
    ("train", "the landing pass (swarm-train.service)", cmd_train, ("--dry!",)),
    ("tune", "the lane cap pass (swarm-tune.service)", cmd_tune, ("--dry!",)),
    ("hamster-feed", "queue review briefs for the hamster lane (hamster-feed.service)", cmd_hamster_feed, ()),
    ("drain", "stop new starts", cmd_flag, ()),
    ("resume", "allow starts again", cmd_flag, ()),
    ("caps", "show lane caps, or set them: swarm caps deepseek=14 devin=5", cmd_caps, ("pairs*", "--no-restart!", "--json!")),
    ("model", "swarm model devin=swe-2-1-max", cmd_model, ("pair", "--no-restart!", "--json!")),
    ("restart", "the one graceful restart after batched edits (drain: no new starts, waits for running jobs; never kills them)", cmd_restart,
     (("--now", FLAG(help="restart at once, no drain, even if the service is under 2 h old (kills running jobs; work is kept)")), "--json!")),
    ("doctor", "one real call per lane, quotes the exact error", cmd_doctor, ("lanes*", "--json!")),
    ("sql", "read-only SELECT on the telemetry DB: swarm sql 'SELECT * FROM lane_day'", cmd_sql, ("query", "--json!")),
    ("telemetry", "swarm telemetry backfill [--dry-run] | export --hours 48 [--out FILE]", cmd_telemetry,
     (("action", {"choices": ("backfill", "export")}), "--dry-run!", ("--hours", INT(48)), "--out",
      ("--root", {"help": "swarm dir to read"}), ("--db", {"help": "telemetry db to read/write"}))),
    ("ab", "on vs off for one lane lever, last 24 h: swarm ab deepseek boost", cmd_ab, ("lane", ("lever", {"help": "boost | speed | variant | model | surge"}), "--json!")),
    ("stats", "settings and their results as JSON (read-only): swarm stats [--window 7d] [--lane L] [--lever boost]; --merged: share of finished builds merged within 6 h, per day", cmd_stats,
     (("--window", {"choices": ("24h", "7d", "all"), "default": "24h"}), "--lane", "--lever", "--merged!")),
    ("fails", "recent failures with cause, blame, detail and brief_head", cmd_fails,
     ("--submitter", "--cause", ("--limit", INT(30)), "--json!")),
    ("bench", "daily per-lane bench and charts from the telemetry views (lane_day): swarm bench [--days 7] [--lane L] [--json] [--out DIR]", cmd_bench,
     (("--days", INT(7)), "--lane", "--json!", ("--out", {"help": "write LANE_BENCH.md, LANE_BENCH.tsv and TOKEN_STUDY.md into DIR (the ops tick does this daily)"}))),
    ("campaign", "campaign view: swarm campaign ID [--plan | --reconcile] (briefs with campaign: ID, or an ASKS row id)", cmd_campaign, ("id", "--plan!", "--reconcile!")),
    ("research", "persistent research track: swarm research status|init|new|relay|arms|referee|score|backoff|artifacts ...", cmd_research,
     (("action", {"choices": ("status", "init", "new", "relay", "arms", "referee", "score", "round", "backoff", "artifacts")}), "args*",
      "--question", "--objective", "--metric", "--direction", ("--baseline", {"type": float}), "--repo", "--lane",
      ("--round", {"type": int}), "--solution-file", "--out", "--out-dir", "--ideas", "--frame", "--brief", "--receipt",
      "--outcome", "--artifact", "--arm", "--dry-run!")),
    ("drops", "dropped.tsv audit: counts then LOST rows (--all adds the rest), classed landed/replaced-landed/replaced-waiting/LOST/operator/closed", cmd_drops,
     (("--days", INT(7)), "--requeue!", "--dry-run!", "--all!")),
    ("landed-verify", "audit the landed ledger against git/proof; dry-run unless --apply removes false rows and requeues their briefs", cmd_landed_verify,
     ("--apply!", ("--root", {"help": argparse.SUPPRESS}))),
    ("study", "token-usage study and rework per UTC day plus the north star per operator-zone day (job-level tokens per landed job split work/review/rebase with n and coverage; low coverage not comparable)", cmd_study, (("--days", INT(7)),)),
    ("feedback", "swarm feedback TEXT [--kind papercut|idea|bug] [--from NAME] | show KEY | close KEY --sha SHA | --stale-reason TEXT | no args lists open and dropped rows", cmd_feedback,
     ("text*", ("--kind", {"choices": ("papercut", "idea", "bug"), "default": "papercut"}), ("--from", {"dest": "from_name"}), "--sha",
      ("--stale-reason", {"dest": "stale_reason"}))),
    ("news", "print the 10 newest SWARM_NEWS.md entries", cmd_news, ()),
    ("notify", "watch brief prefixes for landed_notify: swarm notify add PREFIX [--to MAILBOX] | ls | rm PREFIX", cmd_notify, (),
     {"sub": (("add", ("prefix", ("--to", {"default": _config.status_recipient()}), ("--sender", {"default": "swarm"}), "--json!")), ("ls", ("--json!",)), ("rm", ("prefix", "--json!")))}),
    ("tidy", "remove merged/finished worktrees, scratch paths and old logs", cmd_tidy, ("--dry-run!", "--json!")),
    ("groom", "groom the queue: drop dead, dedupe, batch rb, merge fill kinds, park stale chains, bump rbb pri", cmd_groom, ("--dry-run!",)),
    ("queue-unmerge", "undo a groom batch in queue-merged/INDEX.tsv (refuses once taken)", cmd_queue_unmerge, ("id",)),
    ("deploy", "make main live: build and smoke-test a release, point current at it; --back undoes the last one", cmd_deploy,
     (("sha", {"nargs": "?", "default": "main"}), "--back!", "--list!")),
    ("tick", "what swarm-ops does by hand, every 30 min", cmd_tick, ("--json!",)),
    ("wait", "block until ID... finishes; exit 0 ok / 1 failed with the verdict line, 2 on --timeout; --on-done detaches and is woken by done_push", cmd_wait,
     ("ids+", ("--timeout", INT(None)), "--json!", ("--on-done", {"dest": "on_done", "action": "store_true"}))),
    ("peek", "last lines of a job's output log: swarm peek ID [LINES]", cmd_peek, ("id", ("lines", {"nargs": "?", "type": int}))),
    ("send", "send TEXT to a session: NAME job (batch jobs get a swarm add hint): swarm send ID TEXT...", cmd_send, ("id", "text*")),
    ("queue", "queued-brief counts: swarm queue --by", cmd_queue, ("--by!",)),
    ("unlanded", "list done-but-not-landed work (id, repo, branch, age, verdict, reason), including reviewer branches holding code", cmd_unlanded, ()),
    ("ls", "jobs across queue, taken and done: swarm ls [--json]", cmd_ls, ("--json!",)),
    ("show", "one job: state/lane/branch/age: swarm show ID", cmd_show, ("id",)),
    ("edit", "open a queued brief in place ($EDITOR) and re-lint: swarm edit ID", cmd_edit, ("id",)),
    ("bump", "queue priority: swarm bump ID [N] writes pri: N (higher first, ties by age)", cmd_bump, ("id", "n?")),
    ("ask", "run one prompt read-only on the first healthy lane of a class: swarm ask [--public] [--lane scan|review|plan] [--max-lines N] [--timeout S] PROMPT_FILE", cmd_ask,
     ("prompt_file", ("--public", FLAG(help="the prompt holds nothing private: public-only lanes may take it")),
      ("--lane", {"choices": ("scan", "review", "plan"), "default": "scan"}), ("--max-lines", INT(40)), ("--timeout", INT(60)))),
    ("search", "web search billed to the OMP pass: swarm search QUERY...", cmd_search, ("query+",)),
    ("fw-meter", "timer duty: read the Fireworks plan meter into POOL_USAGE.tsv", cmd_fw_meter, ("--root",)),
    ("flyrouter-guard", "timer duty: on any FlyRouter charge turn that lane off and tell the operator", cmd_flyrouter_guard, ()),
    ("a37-watch", "timer duty: log Agent37 balance, boxes and job counts, then run the care checks", cmd_a37_watch, ()),
]

def _main():
    p = argparse.ArgumentParser(prog="swarm", description=__doc__)
    s = p.add_subparsers(dest="cmd", required=True)
    for row in COMMANDS:
        names, help, fn, args, *opts = row
        f = globals().get(fn.__name__, fn)
        extra = dict(opts[0]) if opts else {}
        sub = extra.pop("sub", None)
        for n in names.split():
            c = s.add_parser(n, help=help, **extra); c.set_defaults(f=f)
            for spec in args: _arg(c, spec)
            if sub:
                ns = c.add_subparsers(dest="action", required=True)
                for sn, sargs in sub:
                    sp = ns.add_parser(sn); sp.set_defaults(f=f)
                    for spec in sargs: _arg(sp, spec)
    a = p.parse_args()
    if acts(a): only_installed(f"swarm {a.cmd}")
    a.f(a)

