"""The `swarm` read verbs: job lists, one job, and the telemetry views. Printed here, argument handling stays in cli."""
from __future__ import annotations

import collections
import datetime as dt
import json
import os
import pathlib
import re
import subprocess
import sys
import time

from swarm.core import brief as _brief, history as _history


def _print_rows(cols, found, cell=lambda v: "" if v is None else str(v)):
    print("\t".join(cols))
    for r in found: print("\t".join(cell(v) for v in r))


def _headers(path):
    return _brief.parse_headers(path.read_text(errors="replace"))[0]


def job_list(root):
    """Every job in queue, taken and done, plus dropped ledger rows: id, lane, state, wait, run, by."""
    rows, out, now = _history.latest_rows_all(root), [], time.time()
    for d, state in (("queue", "queued"), ("taken", "running"), ("done", "done")):
        for p in sorted((root / d).glob("*.md")) if (root / d).exists() else []:
            tid = p.stem; h = _headers(p)
            e = {"id": tid, "lane": h.get("lane") or (rows.get(tid) or ["-", "-"])[1] or "any", "state": state, "wait": None, "run": None, "by": h.get("by") or None}
            if state == "queued": e["wait"] = int(now - p.stat().st_mtime)
            elif state == "running":
                sf = root / "live" / f"{tid}.start"; st = None
                if sf.exists():
                    try: st = float(sf.read_text().strip())
                    except ValueError: pass
                if st is None:
                    st = next((_history.ts_epoch(r.ts) for r in reversed(_history.rows(_history.status_file(root))[-6000:]) if r.job_id == tid and r.status == "start"), None)
                if st:
                    e["wait"] = int(st - p.stat().st_mtime) if st > p.stat().st_mtime else None
                    e["run"] = int(now - st)
            else:
                c = rows.get(tid)
                if c and len(c) > 5 and c[5].endswith("s") and c[5][:-1].isdigit(): e["run"] = int(c[5][:-1])
            out.append(e)
    seen = {e["id"] for e in out}
    return out + [{"id": tid, "lane": c[1], "state": "dropped", "wait": None, "run": None, "by": None} for tid, c in rows.items() if c[3] == "dropped" and tid not in seen]


def queue_counts(root, repo_of):
    """Print queued-brief counts grouped by raw by header, extracted owner, repo and lane."""
    counts, repos = collections.Counter(), {}
    for p in sorted((root / "queue").glob("*.md")) if (root / "queue").exists() else []:
        try: text = p.read_text(errors="replace")
        except OSError: continue
        h = _brief.parse_headers(text)[0]
        cwd = h.get("cwd", "")
        if cwd and cwd not in repos: repos[cwd] = pathlib.Path(repo_of(cwd)).name
        counts[(h.get("by") or "-", _history.brief_owner(p.stem, text, h.get("by")), repos.get(cwd) or "-", h.get("lane") or "any")] += 1
    print("by\towner\trepo\tlane\tcount")
    for (raw, owner, repo, lane), n in sorted(counts.items()):
        print(f"{raw}\t{owner}\t{repo}\t{lane}\t{n}")


def job_show(root, tid, place, brief_path, header, queued_block):
    """Print one job: state, lane, branch, age, where it moved, why it is blocked and its review verdict."""
    state = {"queue": "queued", "taken": "running", "queue-parked": "queued"}.get(place)
    rows = _history.latest_rows_all(root); c = rows.get(tid)
    if state is None:
        state = "dropped" if any(c2[2] == tid and c2[3] == "dropped" for c2 in rows.values()) else ("done" if (root / "done" / f"{tid}.md").exists() else "gone")
    lane = header.get("lane") or (c[1] if c else None)
    branch = "-"; wt = root / "work" / (header.get("worktree") or tid)
    if wt.exists():
        branch = subprocess.run(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True).stdout.strip() or branch
    if branch == "-" and state != "queued": branch = f"lane/{tid}-swarm"
    age = int((time.time() - brief_path.stat().st_mtime) / 60) if brief_path else None
    if age is None and c:
        ep = _history.row_stamp(c)[0]; age = int(max(0, (time.time() - ep) / 60)) if ep is not None else None
    print(f"state: {state}\nlane: {lane or '-'}\nbranch: {branch}\nage: {age if age is not None else '-'} min")
    ran, where, box_why, move_why = None, "host", "", ""
    for r in _history.rows(_history.status_file(root))[-6000:]:
        if r.job_id != tid: continue
        cells = r.raw.split("\t")
        if cells[1] != "-": ran = cells[1]
        ev, det = cells[3], cells[4] if len(cells) > 4 else ""
        if ev == "start": where = "host"
        elif ev == "offloaded to agent37": where, box_why = "box", det
        elif ev.startswith("offload ") and "needs host" in ev: where, box_why = "host", ""
        elif ev in ("requeued", "stopped") and det: move_why = det
    if lane not in (None, "-", "any") and ran and (ran != lane or where == "box"):
        why = (box_why if where == "box" else (move_why or "peer lane")) or "offload"
        print(f"moved: asked lane {lane}, ran lane {ran}, {'box (agent37)' if where == 'box' else 'host'}: {why}")
    if state == "queued":
        qp = root / place / f"{tid}.md"
        if qp.exists():
            try: why = queued_block(qp, root)
            except Exception: why = ""
            if why: print(f"blocked: {why}")
    for name in [f"{tid}.md"] + ([] if tid.startswith("rv") else [f"rv-{tid}.md"]):
        p = root / "reports" / name
        if p.exists():
            verdict = [l for l in p.read_text(errors="replace").splitlines() if re.search(r"(?i)\bVERDICT:", l)]
            if verdict: print(verdict[-1].strip())
            break
    if c and c[3] == "skipped": print(f"skipped: {c[4] if len(c) > 4 else '-'}")
    if c and c[3] == "archived": print(f"reason: archived from {c[4] if len(c) > 4 else '-'}")


LEVERS = {"boost": "boost", "speed": "speed", "variant": "variant", "model": "model_pin", "model_pin": "model_pin", "pin": "model_pin", "frame": "frame", "surge": "surge"}


def query_or_exit(telemetry, cmd, sql, args=()):
    try: return telemetry.query(sql, args)
    except Exception as e: sys.exit(f"swarm {cmd}: {type(e).__name__}: {e}")


def sql_view(telemetry, cmd, sql, args=()):
    _print_rows(*query_or_exit(telemetry, cmd, sql, args))


def study_view(telemetry, days):
    """The token-usage study per UTC day from swarm_study."""
    days = days or 7
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
    sql_view(telemetry, "study", "SELECT * FROM swarm_study WHERE day>=? ORDER BY day", (cutoff,))


def ab_view(telemetry, lane, lever_name):
    """On vs off for one lane lever over the last 24 h (lane any = all lanes)."""
    lever = LEVERS.get(lever_name, lever_name)
    all_lanes = lane in ("any", "all", "*")
    _cols, rows = query_or_exit(telemetry, "ab", "SELECT value, model, models, jobs, ok_pct, med_tps, cost_per_ok, tokens_per_job FROM settings_summary "
                                "WHERE win='24h' AND " + ("lever=?" if all_lanes else "lane=? AND lever=?") + " ORDER BY value='off', value, model", (lever,) if all_lanes else (lane, lever))
    if not rows: print(f"{lane} {lever}: no settings rows in the last 24 h"); return
    _print_rows(["value", "model", "models", "jobs", "ok%", "tok/s", "cost/ok", "tok/job"], rows)
    off = next((r for r in rows if r[0] == "off"), None)
    if off:
        for r in (r for r in rows if r[0] != "off"):
            d = [f"{x - y:+.2f}" if isinstance(x, (int, float)) and isinstance(y, (int, float)) else "-" for x, y in ((r[4], off[4]), (r[5], off[5]), (r[6], off[6]))]
            print(f"{r[0]} vs off: ok {d[0]} pt, tok/s {d[1]}, cost/ok {d[2]}")
    if lever in ("frame", "surge"):
        col = "s.frame" if lever == "frame" else "CASE WHEN s.surge=1 THEN 'on' ELSE 'off' END"
        try:
            _c, rows2 = telemetry.query("SELECT coalesce(nullif(" + col + ",''),'off') value, count(*) jobs, round(100.0*sum(j.ok)/max(1,count(*)),1) ok_pct, "
                                        "round(avg(coalesce(j.tokens_in,0)+coalesce(j.tokens_out,0))) tok_per_job, round(median(j.dur_s),1) med_s, round(100.0*sum(j.landed)/count(*),1) land_pct "
                                        "FROM job_settings s JOIN jobs j ON j.id=s.id WHERE " + ("" if all_lanes else "j.lane=? AND ") + "j.ended>=strftime('%Y-%m-%dT%H:%MZ','now','-24 hours') GROUP BY 1 ORDER BY value='off', value",
                                        () if all_lanes else (lane,))
            _print_rows(["arm", "jobs", "ok%", "tok/job", "med_s", "landed%"], rows2, lambda v: str(v))
        except Exception as e: print(f"{lever} arms: {type(e).__name__}: {e}")


def stats_view(telemetry, sumcols, window, lane, lever):
    """The article numbers as one JSON object: settings_summary rows plus finished attempts split by result."""
    cond, args = [], []
    for col, v in (("win", None if window == "all" else window), ("lane", lane), ("lever", LEVERS.get(lever, lever))):
        if v: cond.append(col + "=?"); args.append(v)
    cols, rows = query_or_exit(telemetry, "stats", "SELECT " + ", ".join(sumcols) + " FROM settings_summary" + (" WHERE " + " AND ".join(cond) if cond else "")
                               + " ORDER BY win, lane, lever, value, model", args)
    out = {"window": window, "rows": [dict(zip(cols, r)) for r in rows]}
    if not lever:
        try: out["results"] = telemetry.results(window, lane=lane)
        except Exception as e: out["results"] = {"error": f"{type(e).__name__}: {e}"}
    print(json.dumps(out))


def fails_view(telemetry, root, submitter, cause, limit):
    """Recent failures with cause, blame, detail and brief_head."""
    old = telemetry.ROOT; telemetry.ROOT = root
    try:
        cols, rows = query_or_exit(telemetry, "fails", "SELECT ts, lane, job, submitter, cause, blame, detail, brief_head FROM failures "
                                   "WHERE (? IS NULL OR submitter=?) AND (? IS NULL OR cause=?) ORDER BY ts DESC, job LIMIT ?",
                                   (submitter, submitter, cause, cause, limit))
    finally: telemetry.ROOT = old
    _print_rows(cols, rows, lambda v: re.sub(r"\s+", " ", "" if v is None else str(v)).strip())


def coverage_warnings(root, telemetry, max_age_s=3600):
    """Coverage warnings for swarm status, cached so each tick does not rerun the full v_coverage query."""
    f = root / "coverage_warnings.json"
    try: c = json.loads(f.read_text())
    except (OSError, ValueError): c = {}
    try:
        if time.time() - float(c.get("at", 0)) < max_age_s: return c.get("warnings", [])
    except (TypeError, AttributeError): pass
    old = telemetry.ROOT; telemetry.ROOT = root
    try:
        con = telemetry.connect(ro=True)
        try: warns = telemetry.coverage_warnings(con)
        finally: con.close()
    finally: telemetry.ROOT = old
    try:
        tmp = f.with_name(f.name + f".{os.getpid()}.tmp"); tmp.write_text(json.dumps({"at": time.time(), "warnings": warns})); os.replace(tmp, f)
    except OSError: pass
    return warns


# what the submitter is told to change, per reason a brief bounces (`swarm lint-brief`, `swarm add`)
BRIEF_FIX = {"cwd_missing": "line 1 must be cwd: /an/absolute/dir that exists (create it or fix the path)",
             "brief_too_large": "shorten it: repeated context goes to a file referenced by path, or pin a lane with a bigger brief_max",
             "no_check": "name the one narrow check to run and the file it must produce",
             "missing_output": "name the output with paths: or collect:, or make the change commit a diff",
             "bad_id": "use an id matching ^[a-z0-9][a-z0-9._-]{2,80}$ with no '--'",
             "duplicate": "use a new id; queue, taken or done already holds this id",
             "empty_task": "write the task: what to change and the check to run",
             "bad_format": "first two lines: cwd: /absolute/dir then lane: any|NAME",
             "vague_pin": "use lane: any, or a lane that exists"}
