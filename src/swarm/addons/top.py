"""swarm top: the composite picture on one screen, stops first. Every figure comes from the functions behind pulse, status
and the queue; this module only picks them and lays them out."""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import time

from swarm.core import brief as _brief
from swarm.core import execute as _execute
from swarm.core import history as sr
from swarm.core import release, settings
from swarm.core.config import site
from swarm.core.landing import archive
from swarm.core.quota import _kind_from_label as _qkind
from swarm.core.tools import of as _tool_of

from . import pulse, regress, research
from .reports import PULSE, UTC

OLD_READING_S = 6 * 3600


def _try(fn, fallback=None):
    """One unreadable source costs its own line, never the screen."""
    try: return fn()
    except (Exception, SystemExit) as e:
        print(f"swarm top: {type(e).__name__}: {e}", file=sys.stderr)
        return fallback


def _json(root, name):
    try: d = json.loads((root / name).read_text(errors="replace"))
    except (OSError, ValueError): d = {}
    return d if isinstance(d, dict) else {}


def short_reason(why):
    """A routed_less reason in a few words, so lanes held for the same thing group together."""
    if why.startswith("quota window hold until "): return "held until " + why.rsplit(" ", 1)[1]
    if why.startswith("quota window: meter") or "quota used up" in why: return "out of quota"
    if why.startswith("tuner "): return why[why.find("(") + 1:].rstrip(")").split(";")[0] or "tuned down"
    return why.split(":")[0].split(" (")[0].split(";")[0]


def service_state(unit):
    try: return subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError): return ""


def host_load(root):
    mem = None
    try: mem = next(int(l.split()[1]) // 1024 for l in open("/proc/meminfo") if l.startswith("MemAvailable:"))
    except (OSError, StopIteration, ValueError): pass
    disk = shutil.disk_usage(root)
    load = os.getloadavg()
    return dict(load1=load[0], load5=load[1], cores=os.cpu_count() or 1, mem_free_mb=mem, disk_used_pct=100 * disk.used / disk.total)



from .pulse import cpu_procs


def outcomes(con, since, until):
    jobs, ok, landed, tokens = con.execute("SELECT count(*), 100.0*avg(coalesce(success,ok)), coalesce(sum(landed),0), sum(coalesce(tok_in_fresh,0)+coalesce(tok_output,0)) FROM jobs WHERE ended>=? AND ended<?", (since, until)).fetchone()
    return dict(jobs=jobs, ok_pct=ok, landed=landed, fresh_tok_per_land=tokens / landed if landed and tokens else None)


def collect(root=None, cfg=None, now=None, extra_stops=()):
    routing, T = PULSE["routing"], PULSE["telemetry"]
    root = pathlib.Path(root if root is not None else PULSE["ROOT"]); now = now or dt.datetime.now(UTC); cfg = cfg or routing.load()
    lanes_cfg = cfg.get("lanes", {}); iso = pulse.iso
    old, T.ROOT = T.ROOT, root
    try:
        con = T.open_ro(root=root)
    except sqlite3.OperationalError:
        if T.db_path(root).exists(): T.ROOT = old; raise
        con = T.connect(path=":memory:")
    try:
        ostate = {**_json(root, "ops_state.json"), **_json(root, "tune_state.json")}
        meters = {l: pulse.lane_quota_rec(root, cfg, l, now) for l in lanes_cfg}
        tunes = pulse.parse_tunes(root, con)
        lasts = {l: next((t for t in reversed(tunes) if t["lane"] == l), None) for l in lanes_cfg}
        routed = _try(lambda: pulse.routed_less(con, cfg, list(lanes_cfg.items()), meters, lasts, tunes, _json(root, "pauses.json"), _json(root, "tick.json"), ostate, now), [])
        run = pulse.running_counts(root, now)
        queued = collections.Counter(sr._lane_of(p) for p in (root / "queue").glob("*.md"))
        slots = pulse.slot_stats(con, root, cfg, now)
        off = pulse.offload_stats(con, root, cfg, now)
        landing = pulse.landing_counts(root, cfg, now)
        day, two = iso(now - dt.timedelta(hours=24)), iso(now - dt.timedelta(hours=48))
        landing["in_6h"] = pulse.landing_times(con, now, day, root.name)[0]
        landing["in_6h_prior"] = pulse.landing_times(con, now, two, root.name, until=day)[0]
        hist = archive._backlog_history(root)
        landing["unmerged"] = sum(hist[max(hist)].values()) if hist else None
        costs = pulse.parse_costs(root); provider = pulse._box_spend_provider(cfg, costs)
        boxes = dict(provider=provider, busy=off["busy"], alive=off["alive"], month=(off["box"] or {}).get("month"), budget=(off["box"] or {}).get("budget"),
                     balance=costs.get((provider, "balance_usd"), (None, None))[1] if provider else None,
                     jobs={p: r["jobs"] for p, r in (_try(lambda: pulse.box_table(con, cfg, now, 24)) or {}).items() if r.get("jobs")})
        unit = str(settings.get("ops.service_unit", cfg))
        done = ostate.get("done_unlanded") or {}   # the tick's own count; recounting takes tens of seconds of git
        evals = dict(now=outcomes(con, day, "9999"), prior=outcomes(con, two, day),
                     research=[dict(id=k, status=q.get("status"), rounds=len(q.get("rounds", []))) for k, q in research.load_ledger(root)["questions"].items() if q.get("status") in ("open", "active")],
                     degraded={l: why for l in lanes_cfg if (why := T.degraded(con, l, now))})
        evals["spark"] = _sparkline(con, now)
        unrecorded = pulse.unrecorded(con, root, now)
        burn_out = {l: _burn_out(root, cfg, l, now, meters.get(l), con) for l in lanes_cfg}
    finally:
        con.close(); T.ROOT = old
    jobs24 = evals["now"]["jobs"]
    snap = sr.snapshot(root, cfg, now.timestamp())
    lanes = {l: dict(run=run.get(l, 0), cap=v.get("cap", 0), queued=queued.get(l, 0), quota=_quota(meters.get(l))) for l, v in lanes_cfg.items() if run.get(l, 0) or (v.get("cap") or 0)}
    for l in lanes:
        q = lanes[l].get("quota")
        if q: q["out_at"] = burn_out.get(l)
    job_server = _job_server(ostate.get("boxload_seen"), now)
    running, total = sum(run.values()), int(cfg.get("schedule", {}).get("total") or 0)
    fill = slots["fill"]
    d = dict(at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), running=running, total=total, queued=sum(queued.values()), queued_by_lane=dict(queued), jobs_24h=jobs24,
             slots=dict(target=slots["target"], **{k: (100 * slots[k][0] / f if slots[k][0] is not None and f else None) for k, f in (("h1", fill[0]), ("h24", fill[1]))}),
             offload=dict(target=off["target"], h1=off["share"]["h1"]["pct"], h24=off["share"]["h24"]["pct"], host_reasons=off["reasons"] or []),
             lanes=lanes, servers=dict(host=host_load(root), job_server=job_server, job_server_expected=bool(site("box_host")), boxes=boxes),
             landing=landing, backfill=_backfill(root, cfg, ostate, now), evals=evals)
    d["stops"] = stops(d, routed=routed, stalled=snap["stalled"], done=done, unit=unit, service=service_state(unit), halted=(root / "STOP").exists(), drain=(root / "DRAIN").exists(),
                       undeployed=release.behind(root), unrecorded=unrecorded, idle=slots["idle"], stuck=_stuck(root), extra=extra_stops)
    d["regressions"] = _try(lambda: regress.flagged_lines(root, now.timestamp(), only_flagged=True), [])
    d["running_jobs"] = running_jobs(root, cfg, lanes_cfg, now)
    return d


def _job_log_path(root, tid):
    try:
        out = pathlib.Path(root) / "out"
        cands = sorted((p for p in out.glob(f"{tid}.*.log") if p.is_file() and p.name.startswith(tid + ".")),
                       key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except OSError:
        cands = []
    return cands[0] if cands else None


# log text is whatever a model or tool printed: no escape or control byte of it may reach the terminal
ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b.?|[\x00-\x1f\x7f-\x9f]")


def _said(log):
    """Printable, non-empty lines from the end of a job log, without the box's own closing speed/token/resource lines."""
    try:
        with log.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 65536))
            text = f.read().decode(errors="replace")
    except OSError:
        return []
    return [c for l in text.split("\n") if (c := ESCAPES.sub("", l.replace("\t", " ")).strip()) and not c.startswith("box-")]


def _activity_ts(path):
    from swarm.core.worker import git
    out = _execute.activity(path, git)
    hits = [int(l) for l in out.splitlines() if l.isdigit()]
    return max(hits) if hits else None


BOX_WHERES = ("box", "sandbox", "sandbox-or-local", "agent37")
QUIET_MIN = 10
RUNNING_MAX = 10
SPARK = "▁▂▃▄▅▆▇█"
BAR = "▏▎▍▌▋▊▉█"


# ideas 1-5 adapted from OpenFactory (MIT, (c) 2026 Agently, github.com/AgentlyLabs/openfactory); no code copied.
def running_jobs(root, cfg, lanes_cfg, now):
    """One row per running job: id, lane, minutes running, last thing it did, quiet state."""
    root = pathlib.Path(root); rows = []
    try:
        taken = sorted((root / "taken").glob("*.md"))
    except OSError:
        taken = []
    st = sr.status_rows(root, 6, at=now.timestamp() if hasattr(now, "timestamp") else now)
    latest = {r[2]: r for r in st if len(r) > 3 and r[2] != "-"}
    starts = {}
    for r in st:
        if len(r) > 3 and r[3] == "start" and (ep := sr.row_stamp(r)[0]) is not None: starts[r[2]] = ep
    for p in taken:
        def one(p=p):
            tid = p.stem
            h = _brief.parse_headers(p.read_text(errors="replace"))[0] if p.exists() else {}
            lane = (latest.get(tid) or ["", "", "", ""])[1] or h.get("lane") or "any"
            started = None
            try: started = float((root / "live" / f"{tid}.start").read_text().strip())
            except (OSError, ValueError): started = starts.get(tid)
            log = _job_log_path(root, tid)
            box = (root / "live" / f"{tid}.box.json").exists() or h.get("where") in BOX_WHERES
            # a box job writes its host log only when it ends, and a log older than this attempt belongs to the last one
            if box or (log and started and _try(lambda: log.stat().st_mtime, 0) < started - 5): log = None
            said = _said(log) if log else []
            quiet = None; silent = _try(lambda: _tool_of(lanes_cfg.get(lane) or {}).silent, False)
            touched = _try(lambda: log.stat().st_mtime) if log and not silent else None
            if touched and now.timestamp() - touched > QUIET_MIN * 60:
                tree = root / "work" / (h.get("worktree") or tid)   # the job's own worktree; a shared checkout moves with other people's work
                act = _try(lambda: _activity_ts(str(tree))) if tree.is_dir() else None
                touched = max(touched, act or 0)
                if now.timestamp() - touched > QUIET_MIN * 60: quiet = int((now.timestamp() - touched) // 60)
            return dict(id=tid, lane=lane,
                        minutes=None if started is None else int((now.timestamp() - started) // 60),
                        last=said[-1][:120] if said else ("(on a box)" if box else "-"), quiet=quiet, silent_tool=bool(silent))
        rows.append(_try(one, None) or {"id": p.stem, "lane": "-", "minutes": None, "last": "-", "quiet": None, "silent_tool": False})
    return rows


def _job_server(seen, now):
    """The tick's last reading of the job server; a missing or half-written one is no reading."""
    try:
        d = dict(load15=seen["load15"], cores=seen["cores"], mem_free_mb=seen["mem"], disk_used_pct=seen["disk_used"], age_min=(now.timestamp() - seen["at"]) / 60)
    except (KeyError, TypeError): return None
    return d if all(isinstance(v, (int, float)) for v in d.values()) else None


def _quota(m):
    if not m or m.get("used_pct") is None: return None
    nr = m.get("next_reset")
    try: reset = nr.timestamp() if hasattr(nr, "timestamp") else float(nr)
    except (TypeError, ValueError): reset = None
    return dict(used_pct=m["used_pct"], window=(m.get("binding") or [""])[0], age_s=m.get("age_s"), reset_at=reset)


def _burn_out(root, cfg, lane, now, rec, con):
    """When this lane's binding window runs out at the current meter pace, 'MM-DD HH:MMZ', or None."""
    try:
        if not rec or con is None or not rec.get("binding"): return None
        kind = rec["binding"][0]
        rows = con.execute("SELECT window, used_frac FROM meter WHERE lane=?", (lane,)).fetchall()
        readings = sum(1 for w, _ in rows if _qkind(str(w)) == kind)
        if readings < 3: return None
        text = PULSE["telemetry"].burn_block(root, cfg, lane, now, rec)
    except Exception as e:
        print(f"swarm top: {type(e).__name__}: {e}", file=sys.stderr); return None
    s = str(text); i = s.find("out ")
    if i < 0: return None
    rest = s[i + 4:]; j = rest.find(" pace")
    val = (rest[:j] if j >= 0 else rest).strip()
    return None if val in ("", "-") else val


def _sparkline(con, now):
    """14-day sparkline of landed jobs per day, oldest day first."""
    try:
        rows = con.execute("SELECT substr(ended,1,10), count(*) FROM jobs WHERE coalesce(landed,0)=1 AND ended>=? GROUP BY 1",
                           (pulse.iso(now - dt.timedelta(days=14)),)).fetchall()
    except Exception:
        rows = []
    per = {d: int(n) for d, n in rows}
    days = [pulse.iso(now - dt.timedelta(days=13 - i))[:10] for i in range(14)]
    vals = [per.get(d, 0) for d in days]
    top = max(vals) or 1
    return "".join(SPARK[min(7, int(v * 7 / top))] for v in vals)


def _stuck(root):
    try: return len((root / "STUCK.md").read_text(errors="replace").strip().splitlines())
    except OSError: return 0


def _backfill(root, cfg, ostate, now):
    rows = _json(root, "refill.json").get("rows")
    ts = [r["ts"] for r in (rows or {}).values() if isinstance(r, dict) and isinstance(r.get("ts"), (int, float))]
    last = max(ts, default=None)
    loop = (ostate.get("model_loops") or {}).get("fill") or {}
    return dict(refill_on=bool(settings.get("refill.enabled", cfg)), refill_low=int(settings.get("refill.low", cfg)), drafted=len(ts),
                last_drafted_h=None if last is None else (now.timestamp() - last) / 3600, fill_result=loop.get("result"))


def stops(d, *, routed, stalled, done, unit, service, halted, drain, undeployed, unrecorded, idle, stuck, extra):
    """What is stopped or waiting on someone, worst first."""
    out = []
    if service and service != "active": out.append(f"runner {unit} is {service}: nothing starts")
    out += [s for s in extra if s]
    if halted: out.append("STOP file present: nothing starts")
    if drain and not any(str(s).startswith("held:") for s in out): out.append("drain file present: no new jobs")
    by = collections.defaultdict(list)
    for r in routed:
        if not r["cap"] or r["reason"].startswith("quota window hold"): by[short_reason(r["reason"])].append(r["lane"])   # a hold blocks whatever the cap says
    held = sorted((why.removeprefix("held until "), by.pop(why)) for why in list(by) if why.startswith("held until "))
    out += [f"lanes off, {why}: {', '.join(names)}" for why, names in sorted(by.items(), key=lambda kv: -len(kv[1]))]
    if held: out.append("lanes held until: " + "; ".join(f"{at} {', '.join(names)}" for at, names in held))
    out += [f"lane {l} idle: {(i or {}).get('why', i) if isinstance(i, dict) else i}" for l, i in sorted((idle or {}).items()) if d["queued"] and d["lanes"].get(l, {}).get("cap")]
    if stalled: out.append(f"{len(stalled)} queued over 10 min with a free lane slot, oldest {stalled[0]['id']} ({stalled[0]['lane']}, {stalled[0]['age_min']} min)")
    if stuck: out.append(f"{stuck} lines in STUCK.md")
    land = d["landing"]
    if land["needs_owner"]: out.append(f"{land['needs_owner']} branches need an owner to land")
    holds = collections.defaultdict(list)
    for h in land["holds"]: holds[h["repo"], h["owner"]].append(h)
    for (repo, owner), hs in holds.items():
        waiting = len({b for h in hs for b in h["branches"]})
        if waiting: out.append(f"landing held on {repo} by {owner}{f' ({len(hs)} holds)' if len(hs) > 1 else ''}, {waiting} waiting: {hs[0]['why']}")
    if (done or {}).get("n"): out.append(f"{done['n']} finished jobs not landed after {done['after_h']} h")
    js = d["servers"]["job_server"]
    if d["servers"]["job_server_expected"] and not js: out.append("job server: no reading")
    if unrecorded: out.append(f"telemetry has not recorded {unrecorded} finished jobs")
    if undeployed: out.append(f"{undeployed} merges on main are not deployed (swarm deploy)")
    return out


def _n(v, fmt="{:.0f}", none="-"): return none if v is None else fmt.format(v)


def headline(d):
    h = d["servers"]["host"]
    load = f"this host load {h['load1']:.0f} on {h['cores']} cores" + (", overloaded" if h["load1"] > 1.5 * h["cores"] else "")
    return f"{d['running']}/{d['total']} slots, {d['queued']} queued, {d['jobs_24h']} jobs in 24h, {len(d['stops'])} stops, {load}"


def _ts_label(u, now):
    try:
        tu, tn = time.gmtime(u), time.gmtime(now.timestamp() if hasattr(now, "timestamp") else now)
        fmt = "%H:%MZ" if (tu.tm_year, tu.tm_yday) == (tn.tm_year, tn.tm_yday) else "%m-%d %H:%MZ"
        return time.strftime(fmt, tu)
    except (OSError, ValueError, OverflowError): return str(u)


def render(d, color=False, width=100, clock=None):
    paint = lambda code, s: f"\x1b[{code}m{s}\x1b[0m" if color else s
    out = []
    def line(s, code=None):
        for part in textwrap.wrap(s, width, subsequent_indent="      ") or [""]:
            out.append(paint(code, part) if code else part)
    def title(s): line(""); line(s, "1")
    line(f"SWARM {clock or d['at']}", "1"); line(headline(d))
    title("STOPS")
    for s in d["stops"] or ["none"]: line("  " + s, "31" if d["stops"] else "32")
    if d.get("regressions"):
        title("REGRESSIONS")
        for s in d["regressions"]: line("  " + s, "31")
    title("RUNNING")
    _rows = d.get("running_jobs") or []
    for r in _rows[:RUNNING_MAX]:
        flag = "silent tool" if r.get("silent_tool") else (f"quiet {r['quiet']} min" if r.get("quiet") else "")
        mins = f"{r['minutes']}m" if r.get("minutes") is not None else "-"
        row = f"  {r['id'][:38]:38} {r['lane'][:11]:11} {mins:>4}  " + (f"[{flag}] " if flag else "") + r["last"]
        out.append(paint("33", row[:width]) if r.get("quiet") else row[:width])
    if len(_rows) > RUNNING_MAX: line(f"  +{len(_rows) - RUNNING_MAX} more")
    title("PULSE                                     1h     24h   target")
    for name, k in (("Slots used while work waits", "slots"), ("Work run off this host", "offload")):
        v = d[k]; low = v["h1"] is not None and v["target"] and v["h1"] < v["target"]
        line(f"  {name:38}{_n(v['h1'], '{:.0f}%'):>6}{_n(v['h24'], '{:.0f}%'):>8}{_n(v['target'] or None, '{:.0f}%'):>9}", "33" if low else None)
    if d["offload"]["host_reasons"]:
        line("  ran here (24h): " + "; ".join(f"{w} {n}" for w, n in d["offload"]["host_reasons"]))
        line("  ids: swarm sql \"SELECT j.job, coalesce(s.host_reason,'') why FROM jobs j LEFT JOIN job_settings s ON s.id=j.id WHERE j.where_run='host' AND j.ended>=strftime('%Y-%m-%dT%H:%MZ','now','-24 hours')\"" )
    title("LANES            run/cap  queued  quota used")
    quiet = []
    try: now = dt.datetime.strptime(d["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (KeyError, ValueError): now = dt.datetime.now(UTC)
    for l, v in sorted(d["lanes"].items(), key=lambda kv: (-kv[1]["run"], -kv[1]["cap"], kv[0])):
        q = v["quota"]
        if not (v["run"] or v["queued"] or q):
            quiet.append(f"{l} {v['cap']}"); continue
        used = "no reading" if not q else f"{q['used_pct']:.0f}% of {q['window'] or 'window'}" + (f" ({q['age_s'] / 3600:.0f}h old)" if (q["age_s"] or 0) > OLD_READING_S else "")
        tail = ""
        if q:
            eighths = q["used_pct"] * 8 / 100
            bar = "█" * int(eighths) + (BAR[min(7, int((eighths - int(eighths)) * 8))] if eighths % 1 else "")
            tail = f" {bar}"
            if q.get("reset_at"): tail += " resets " + _ts_label(q["reset_at"], now)
            if q.get("out_at"): tail += " out " + q["out_at"]
        line(f"  {l:14} {v['run']:>3}/{v['cap']:<4} {v['queued'] or '':>5}   {used}{tail}", "33" if q and q["used_pct"] >= 90 else None)
    if quiet: line("  free, no reading (cap): " + ", ".join(quiet))
    title("SERVERS")
    s = d["servers"]; h, j, b = s["host"], s["job_server"], s["boxes"]
    line(f"  this host   load {h['load1']:.0f} ({h['load5']:.0f} over 5m) on {h['cores']}; {_n(h['mem_free_mb'] and h['mem_free_mb'] / 1024)} GB free; disk {h['disk_used_pct']:.0f}% full",
         "31" if h["load1"] > 1.5 * h["cores"] else None)
    if j: line(f"  job server  load {j['load15']:.0f} (15m) on {j['cores']}; {j['mem_free_mb'] / 1024:.0f} GB free; disk {j['disk_used_pct']:.0f}% full; read {j['age_min']:.0f}m ago",
               "31" if j["load15"] > 1.5 * j["cores"] else None)
    if b["provider"] or b["jobs"]:
        parts = [f"{b['busy']} slots busy" if b["busy"] else None, f"{b['alive']} boxes" if b["alive"] is not None else None,
                 f"${b['balance']:.0f} left" if b["balance"] is not None else None,
                 f"${b['month']:.0f}/month pace" + (f" (target ${b['budget']:.0f})" if b["budget"] else "") if b["month"] is not None else None]
        line(f"  {b['provider'] or 'boxes':11} " + ("; ".join(p for p in parts if p) or "no reading"))
        if b["jobs"]: line("  jobs 24h    " + ", ".join(f"{p} {n}" for p, n in sorted(b["jobs"].items(), key=lambda kv: -kv[1])))
    title("LANDING")
    land = d["landing"]
    line(f"  {land['ready']} waiting for the train, {land['merged_today']} merged today, {land['resolving']} resolving, {land['needs_owner']} need an owner")
    line(f"  landed within 6h: {_n(land['in_6h'], '{:.0f}%')} (day before {_n(land['in_6h_prior'], '{:.0f}%')})"
         + (f"; {land['unmerged']} unmerged lane branches" if land["unmerged"] is not None else ""))
    title("BACKFILL")
    bf = d["backfill"]
    line("  queue by lane: " + (", ".join(f"{l} {n}" for l, n in sorted(d["queued_by_lane"].items(), key=lambda kv: -kv[1])) or "empty"), "33" if not d["queued"] else None)
    line(f"  auto refill {'on' if bf['refill_on'] else 'off'} (drafts under {bf['refill_low']} queued); {bf['drafted']} drafted" + (f", last {bf['last_drafted_h']:.0f} h ago" if bf["last_drafted_h"] is not None else ""))
    if bf["fill_result"]: line(f"  standing repo work: {textwrap.shorten(str(bf['fill_result']), 90, placeholder=' …')}")
    title("EVALS")
    e = d["evals"]; a, p = e["now"], e["prior"]
    line(f"  jobs ok {_n(a['ok_pct'], '{:.0f}%')} (day before {_n(p['ok_pct'], '{:.0f}%')}); landed {a['landed']} ({p['landed']}); "
         f"fresh tokens per landed job {_n(a['fresh_tok_per_land'] and a['fresh_tok_per_land'] / 1000, '{:.0f}k')} ({_n(p['fresh_tok_per_land'] and p['fresh_tok_per_land'] / 1000, '{:.0f}k')})")
    for q in e["research"]: line(f"  research {q['id']}: {q['status']}, {q['rounds']} rounds")
    for l, why in e["degraded"].items(): line(f"  degraded {l}: {why}", "31")
    if e.get("spark"): line(f"  landed/day {e['spark']} (14d)")
    line(""); line("more: swarm pulse (all figures), swarm status (jobs), swarm quota-pulse (plans)", "2")
    return "\n".join(out)


def main(argv=None, extra_stops=None):
    """swarm top: stops first, then pulse, lanes, servers, landing, backfill and evals on one screen."""
    p = argparse.ArgumentParser(prog="swarm top", description=main.__doc__)
    p.add_argument("--json", action="store_true"); p.add_argument("--watch", nargs="?", type=int, const=60, metavar="SECONDS")
    a = p.parse_args(argv)
    tty = sys.stdout.isatty()
    color = tty and not os.environ.get("NO_COLOR")
    prev_stops = None
    while True:
        d = collect(extra_stops=extra_stops() if extra_stops else ())
        clock = time.strftime("%Y-%m-%d %H:%M %Z")
        text = json.dumps(d, default=str, indent=1) if a.json else render(d, color, width=shutil.get_terminal_size((100, 40)).columns, clock=clock)
        if a.watch is None: print(text); return
        lines = text.splitlines()
        rows = shutil.get_terminal_size((100, 40)).lines - 1
        if not a.json and len(lines) > rows:
            keep = lines[:rows - 1]
            text = "\n".join(keep + [f"+{len(lines) - len(keep)} more lines"])
        stops_now = [re.sub(r"\d", "", s) for s in (d.get("stops") or [])]
        bell = tty and prev_stops is not None and any(s not in prev_stops for s in stops_now)
        if bell: sys.stdout.write("\a"); sys.stdout.flush()
        prev_stops = stops_now
        print(("\x1b[2J\x1b[H" if tty else "") + text, flush=True)
        try: time.sleep(max(5, a.watch))
        except KeyboardInterrupt: return
