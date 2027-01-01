"""The `swarm` read verbs: job lists, one job, and the telemetry views. Printed here, argument handling stays in cli."""
from __future__ import annotations

import collections
import concurrent.futures
import datetime as dt
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time

from swarm.core import brief as _brief, config as _config, history as _history, prompt as _prompt
from swarm.core.landing import review as _review, after as _landed_after
from swarm.core.paths import CHAIN
from swarm.addons.stats_calc import MATURE_AFTER_S, _bootstrap_diff, _bootstrap_mean, _bootstrap_share, _share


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
                if st is None: st = next((_history.ts_epoch(r.ts) for r in reversed(_history.rows(_history.status_file(root))[-6000:]) if r.job_id == tid and r.status == "start"), None)
                if st: e["wait"] = int(st - p.stat().st_mtime) if st > p.stat().st_mtime else None; e["run"] = int(now - st)
            else:
                c = rows.get(tid)
                if c and len(c) > 5 and c[5].endswith("s") and c[5][:-1].isdigit(): e["run"] = int(c[5][:-1])
            out.append(e)
    seen = {e["id"] for e in out}
    return out + [{"id": tid, "lane": c[1], "state": "dropped", "wait": None, "run": None, "by": None} for tid, c in rows.items() if c[3] == "dropped" and tid not in seen]


def mine_lines(root, who, now=None):
    """One line per queued, running or done brief whose by: header names the caller: id, state, lane, age."""
    root, now, who = pathlib.Path(root), time.time() if now is None else now, (who or "").strip().lower()
    if not who: return []
    rows, out = _history.latest_rows_all(root), []
    for d, state in (("queue", "queued"), ("taken", "running"), ("done", "done")):
        for p in sorted((root / d).glob("*.md")) if (root / d).exists() else []:
            try: text = p.read_text(errors="replace")
            except OSError: continue
            h = _brief.parse_headers(text)[0]
            by = (h.get("by") or "").strip().lower()
            if not by or (_history.owner_part(by) != _history.owner_part(who) and by != who): continue
            tid = p.stem
            lane = h.get("lane") or (rows.get(tid) or ["-", "-"])[1] or "any"
            if state == "running":
                try: at = float((root / "live" / f"{tid}.start").read_text().strip())
                except (OSError, ValueError): at = p.stat().st_mtime
            elif state == "done":
                c = rows.get(tid); at = (_history.row_stamp(c)[0] if c else None) or p.stat().st_mtime
            else: at = p.stat().st_mtime
            out.append((tid, state, lane, max(0, int((now - at) / 60))))
    return out


def queue_counts(root, repo_of):
    """Print queued-brief counts grouped by raw by header, extracted owner, repo and lane."""
    counts, repos = collections.Counter(), {}
    for p in sorted((root / "queue").glob("*.md")) if (root / "queue").exists() else []:
        try: text = p.read_text(errors="replace")
        except OSError: continue
        h = _brief.parse_headers(text)[0]; cwd = h.get("cwd", "")
        if cwd and cwd not in repos: repos[cwd] = pathlib.Path(repo_of(cwd)).name
        counts[(h.get("by") or "-", _history.brief_owner(p.stem, text, h.get("by")), repos.get(cwd) or "-", h.get("lane") or "any")] += 1
    print("by\towner\trepo\tlane\tcount")
    for (raw, owner, repo, lane), n in sorted(counts.items()):
        print(f"{raw}\t{owner}\t{repo}\t{lane}\t{n}")


def job_show(root, tid, place, brief_path, header, queued_block, host_reason=""):
    """Print one job: state, lane, branch, age, where it moved, why it is blocked and its review verdict."""
    state = {"queue": "queued", "taken": "running", "queue-parked": "queued"}.get(place)
    rows = _history.latest_rows_all(root); c = rows.get(tid)
    if state is None: state = "dropped" if any(c2[2] == tid and c2[3] == "dropped" for c2 in rows.values()) else ("done" if (root / "done" / f"{tid}.md").exists() else "gone")
    lane = header.get("lane") or (c[1] if c else None)
    branch = "-"; wt = root / "work" / (header.get("worktree") or tid)
    if wt.exists(): branch = subprocess.run(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True).stdout.strip() or branch
    if branch == "-" and state != "queued": branch = f"lane/{tid}-swarm"
    age = int((time.time() - brief_path.stat().st_mtime) / 60) if brief_path else None
    if age is None and c: ep = _history.row_stamp(c)[0]; age = int(max(0, (time.time() - ep) / 60)) if ep is not None else None
    print(f"state: {state}\nlane: {lane or '-'}\nbranch: {branch}\nage: {age if age is not None else '-'} min")
    ran, where, box_why, move_why, box_ev = None, "host", "", "", ""
    for r in _history.rows(_history.status_file(root))[-6000:]:
        if r.job_id != tid: continue
        cells = r.raw.split("\t")
        if cells[1] != "-": ran = cells[1]
        ev, det = cells[3], cells[4] if len(cells) > 4 else ""
        if ev == "start": where = "host"
        elif ev in ("offloaded to agent37", "offloaded to ssh"): where, box_why, box_ev = "box", det, ev
        elif ev.startswith("offload ") and "needs host" in ev: where, box_why = "host", ""
        elif ev in ("requeued", "stopped") and det: move_why = det
    if lane not in (None, "-", "any") and ran and (ran != lane or where == "box"):
        why = (box_why if where == "box" else (move_why or "peer lane")) or "offload"; print(f"moved: asked lane {lane}, ran lane {ran}, {('box (ssh)' if box_ev == 'offloaded to ssh' else 'box (agent37)') if where == 'box' else 'host'}: {why}")
    if state == "queued":
        try: why = queued_block(root / place / f"{tid}.md", root) if (root / place / f"{tid}.md").exists() else ""
        except Exception: why = ""
        if why: print(f"blocked: {why}")
        if host_reason: print(host_reason)
    review_file = ""
    for name in [f"{tid}.md"] + ([] if tid.startswith("rv") else [f"rv-{tid}.md"]):
        p = root / "reports" / name
        if p.exists():
            verdict = [l for l in p.read_text(errors="replace").splitlines() if re.search(r"(?i)\bVERDICT:", l)]; print(verdict[-1].strip()) if verdict else None
            review_file = f"reports/{name}"; break
    if not review_file:
        try:
            rec = json.loads((root / "out" / f"{tid}.json").read_text(errors="replace"))
            files = [f for f in (rec.get("files_changed") or []) if isinstance(f, str) and re.search(r"(^|/)(?:reports/|REVIEW[-_]|RV\d?[-_]|REPORT|AUDIT-).*\.md$", f, re.I)]
            review_file = files[0] if files else ""
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    if review_file: print(f"review: {review_file}")
    if c and c[3] == "skipped": print(f"skipped: {c[4] if len(c) > 4 else '-'}")
    if c and c[3] == "archived": print(f"reason: archived from {c[4] if len(c) > 4 else '-'}")
    if c and "check failed on the base too" in " ".join(c[3:6]):
        print("check: failed on the base too (the check already fails on the base commit, so the job is not blamed)")


LEVERS = {"boost": "boost", "speed": "speed", "variant": "variant", "thinking": "thinking", "model": "model_pin", "model_pin": "model_pin", "pin": "model_pin", "frame": "frame", "surge": "surge"}


def query_or_exit(telemetry, cmd, sql, args=()):
    try: return telemetry.query(sql, args)
    except Exception as e: print(f"swarm {cmd}: {type(e).__name__}: {e}", file=sys.stderr); raise SystemExit(2)


def sql_view(telemetry, cmd, sql, args=(), as_json=False):
    cols, rows = query_or_exit(telemetry, cmd, sql, args)
    if as_json: print(json.dumps([dict(zip(cols, r)) for r in rows]))
    else: _print_rows(cols, rows)


_RV_NODIFF = re.compile(r"-nodiff(?=(?:-cont|-retry|-rq\d*|-again\d*|-r\d+)*$)")

_TRACE_COLS = ("id", "job", "lane", "brief_id", "attempt_no", "kind", "brief_type", "repo", "git_repo", "queued", "started", "ended", "wait_s", "dur_s",
               "ok", "success", "fail_cause", "tokens_in", "tokens_out", "tokens_est", "cost_usd", "cost_source", "tool_calls", "base_sha", "head_sha", "landed", "caller", "ask_id", "tok_cache_read",
               "routing_version", "prompt_version", "first_edit_ts", "tests_started", "tests_ended", "review_job_id")


def _table_rows(con, sql, args=()):
    cur = con.execute(sql, args)
    return [dict(zip((d[0] for d in cur.description), r)) for r in cur.fetchall()]


def _table_cols(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _rows_existing(con, table, cols, where="", args=(), key=(), order=()):
    """Rows over the columns an old/partial migrated db really has; missing columns read as None."""
    have = _table_cols(con, table)
    pick = [c for c in cols if c in have]
    if not pick or any(k not in have for k in key): return []
    sql = f"SELECT {', '.join(pick)} FROM {table}" + (f" WHERE {where}" if where else "")
    if order: sql += " ORDER BY " + (", ".join(c for c in order if c in have) or "rowid")
    rows = _table_rows(con, sql, args)
    for r in rows:
        for c in cols: r.setdefault(c, None)
    return rows


def _tail(path, limit=200_000):
    try:
        with pathlib.Path(path).open("rb") as fh:
            fh.seek(0, os.SEEK_END); size = fh.tell(); fh.seek(max(0, size - limit))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _trace_verdict(root, job, lane):
    if not root: return None
    out = pathlib.Path(root) / "out"
    if lane:
        path = out / f"{job}.{lane}.log"
        return _review.review_outcome(_tail(path))[0] if path.exists() else None
    paths = sorted(out.glob(f"{job}.*.log"))[:1]
    return _review.review_outcome(_tail(paths[0]))[0] if paths and paths[0].exists() else None


_RB_REPLAY = re.compile(r"rb-swarm-(.+)$")


def _replay_brief_of(tid):
    """The replayed brief inside a replay id (rb-swarm-<brief>, rv-rb-swarm-<brief>), else None."""
    m = re.match(r"rv\d*-(.+)$", tid or "")
    j = m[1] if m else tid
    m2 = _RB_REPLAY.match(j or "")
    return m2.group(1) if m2 else None


def _merge_message(repo, sha, cache):
    """One merge commit's message, read once per sha; a missing repo or sha reads empty."""
    if not sha: return ""
    if (repo, sha) not in cache:
        try:
            p = subprocess.run(["git", "-C", str(repo or "."), "log", "-1", "--format=%B", sha], capture_output=True, text=True, errors="replace", timeout=60)
            cache[repo, sha] = p.stdout if p.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError): cache[repo, sha] = ""
    return cache[repo, sha]


def _replay_contains(root, brief, replay_land, jobs, cache):
    """True when a landed replay contains this brief's work: the replay brief is named after it, its brief text names it, its merge commit names it, or the brief's own head commit is part of the replay merge."""
    if _replay_brief_of(replay_land.get("brief_id")) == brief: return True
    br = str(replay_land.get("branch") or "").split("/")[-1].removesuffix("-swarm")
    if _replay_brief_of(br) == brief: return True
    from swarm.core import notify as _notify
    texts = [_notify.brief_text(root, replay_land.get("brief_id")) or ""]
    for r in jobs:
        if r.get("brief_id") != replay_land.get("brief_id"): continue
        texts.append(_notify.brief_text(root, r.get("job")) or "")
    for t in texts:
        if re.search(r"(?<![A-Za-z0-9])" + re.escape(brief) + r"(?![A-Za-z0-9])", t or ""): return True
    msg = _merge_message(replay_land.get("repo"), replay_land.get("merge_sha"), cache)
    if re.search(r"(?<![A-Za-z0-9])" + re.escape(brief) + r"(?![A-Za-z0-9])", msg): return True
    head = next((r.get("head_sha") for r in jobs if r.get("brief_id") == brief and r.get("head_sha")), None)
    merge = replay_land.get("merge_sha")
    if head and merge:
        key = ("anc", head, merge)
        if key not in cache:
            try:
                p = subprocess.run(["git", "-C", str(replay_land.get("repo") or "."), "merge-base", "--is-ancestor", head, merge], capture_output=True, timeout=60)
                cache[key] = p.returncode == 0
            except (OSError, subprocess.SubprocessError): cache[key] = False
        if cache[key]: return True
    return False


def _replay_lands_rows(con):
    """Landed replay rows of the lands table itself: replays of other asks still credit the briefs they replay."""
    cols = ("brief_id", "repo", "branch", "merge_sha", "job_row_id", "basis", "ts", "proof_ts", "outcome")
    try:
        return [dict(zip(cols, r)) for r in con.execute(
            "SELECT brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome FROM lands WHERE outcome IS NULL AND merge_sha IS NOT NULL AND (brief_id LIKE 'rb-swarm-%' OR branch LIKE '%rb-swarm-%')")]
    except sqlite3.Error:
        return []


def _replay_landed(root, brief, jobs, lands):
    """(state, merge sha, ts, branch) crediting a brief whose work landed inside a landed replay, else None."""
    cache = {}
    for l in lands:
        if l.get("outcome") or not l.get("merge_sha"): continue
        if not (_replay_brief_of(l.get("brief_id")) or str(l.get("brief_id") or "").startswith("rb-swarm-")): continue
        if not _replay_contains(root, brief, l, jobs, cache): continue
        return ("landed", l.get("merge_sha"), l.get("ts"), l.get("branch"))
    return None


def _rv_target(job):
    """The reviewed job id inside an rv-/rv2- review job name, else None."""
    m = re.match(r"rv\d*-(.+)$", job or "")
    return _RV_NODIFF.sub("", m[1], count=1) if m else None


def _bus_file_cfg():
    try:
        with open(os.path.expanduser(os.environ.get("AGENT_HOST_BUS_CONFIG") or "~/.config/agent-host/bus.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _bus_board():
    cfg = _bus_file_cfg()
    value = os.environ.get("AGENT_HOST_BUS_BACKEND") or cfg.get("backend") or "old"
    return str(value).strip().lower() == "board"


def _board_db_path():
    cfg = _bus_file_cfg()
    value = os.environ.get("AGENT_HOST_BOARD_DB") or cfg.get("board_db")
    if value:
        return pathlib.Path(str(value)).expanduser()
    base = (os.environ.get("AGENT_HOST_BOARD_DATA_DIR") or cfg.get("board_data_dir")
            or "~/agent-host-chat-control/state/board")
    return pathlib.Path(str(base)).expanduser() / "board.db"


def _bus_db_path():
    """The coordination bus state db: AGENT_HOST_STATE_DB when set, else board.db in board mode, else state/state.sqlite beside the configured site.bus tool; None when no bus is configured."""
    env = os.environ.get("AGENT_HOST_STATE_DB")
    if env: return pathlib.Path(env).expanduser()
    if _bus_board(): return _board_db_path()
    bus = _config.site_path("bus")
    return bus.parent.parent / "state" / "state.sqlite" if bus else None


def bus_messages(ask_id):
    """(all rows, latest 3, reason) of the ask's bus messages, read-only; reason says so when no bus is configured or the db is missing or unreadable."""
    path = _bus_db_path()
    if path is None:
        return None, None, "no bus configured"
    if not path.exists():
        return None, None, f"no bus db at {path}"
    cols = ("sequence", "sender", "recipient", "task_id", "kind", "summary", "created_at")
    board = _bus_board() and not os.environ.get("AGENT_HOST_STATE_DB")
    where = "task_id=? AND class='mail'" if board else "task_id=?"
    sql = "SELECT sequence,sender,recipient,task_id,kind,summary,created_at FROM coordination_messages WHERE " + where + " ORDER BY sequence"
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as e:
        return None, None, f"no bus db at {path} ({type(e).__name__}: {e})"
    try:
        rows = [dict(zip(cols, r)) for r in con.execute(sql, (f"asks-{ask_id}",))]
        latest = [dict(zip(cols, r)) for r in con.execute(sql + " DESC LIMIT 3", (f"asks-{ask_id}",))]
        return rows, latest, None
    except sqlite3.Error as e:
        return None, None, f"no bus messages at {path} ({type(e).__name__}: {e})"
    finally:
        con.close()


def _brief_cost_rows(jobs, brief):
    """Every attempt and review of one brief: its own jobs and retries, reviews of any of them, and replay jobs rb-swarm-<brief> with their reviews."""
    own = [r for r in jobs if not r["review"] and (r.get("brief_id") == brief or _replay_brief_of(r.get("job")) == brief)]
    reviewed = {r.get("job") for r in own}
    revs = {}
    for r in jobs:
        if not r["review"]: continue
        if _replay_brief_of(r.get("job")) == brief or r.get("review_of") == brief or _rv_target(r.get("job")) in reviewed:
            revs[r.get("id") or r.get("job")] = r
    return own + list(revs.values())


def trace_data(con, ask, root=None):
    """One ask's telemetry rows, commit tips and landing rows. The join surface for bus work is explicit: jobs.ask_id plus jobs.job."""
    aid = _brief.ask_id(ask)
    if not aid: raise ValueError(f"trace: {ask!r} is not an ASKS id")
    have = _table_cols(con, "jobs")
    pick = [c for c in _TRACE_COLS if c in have]
    if "ask_id" not in have: raise ValueError("trace: jobs.ask_id is missing; telemetry is not migrated")
    timing = [c for c in ("queued", "started", "ended") if c in have]
    order = [f"coalesce({', '.join(timing)}, '')"] if timing else []
    order += [c for c in ("started", "ended", "job", "id") if c in have]
    jobs = _table_rows(con, f"SELECT {', '.join(pick)} FROM jobs WHERE ask_id=? ORDER BY {', '.join(order) or 'rowid'}", (aid,))
    for r in jobs:
        for c in _TRACE_COLS: r.setdefault(c, None)
    for r in jobs:
        r["repo_name"] = r.get("git_repo") or r.get("repo") or ""
        r["task"] = CHAIN.sub("", r.get("job") or "")
        m = re.match(r"rv\d*-(.+)$", r.get("job") or "")
        r["review_of"] = CHAIN.sub("", _RV_NODIFF.sub("", m[1], count=1)) if m else None
        r["review"] = bool(r.get("kind") == "rv" or (r.get("job") or "").startswith(("rv", "rvb-")))
        if not r["review"] and r.get("brief_type") == "review": r["brief_type"] = "build"   # rows stored before build names were read as builds
        r["verdict"] = _trace_verdict(root, r.get("job"), r.get("lane")) if r["review"] else None
    for r in jobs:
        ids = [i for i in (r.get("review_job_id") or "").split(",") if i]
        revs = [x for x in jobs if x.get("job") in ids]
        starts = [x["started"] for x in revs if x.get("started")]
        ends = [x["ended"] for x in revs if x.get("ended")]
        r["review_started"] = min(starts) if starts else None
        r["review_ended"] = max(ends) if ends else None
    briefs = sorted({r.get("brief_id") or CHAIN.sub("", r.get("job") or "") for r in jobs if not r["review"]} - {""})
    lands, tasks = [], {}
    if briefs:
        qs = ",".join("?" * len(briefs))
        land_cols = ("brief_id", "repo", "branch", "merge_sha", "job_row_id", "basis", "ts", "proof_ts", "outcome", "live_ts",
                     "reverted_sha", "repaired_brief", "repaired_ts", "asked_again_ts")
        lands = _rows_existing(con, "lands", land_cols, f"brief_id IN ({qs})", briefs, key=("brief_id",), order=("ts", "brief_id"))
        task_cols = ("id", "state", "step", "branch", "source_sha", "landed_sha", "created", "changed")
        tasks = {r["id"]: r for r in _rows_existing(con, "task", task_cols, f"id IN ({qs})", briefs, key=("id",))}
    by_brief = {b: [] for b in briefs}
    replays_lands = lands + _replay_lands_rows(con)
    for r in jobs:
        if not r["review"]: by_brief.setdefault(r.get("brief_id") or r["task"], []).append(r)
    land_rows = []
    for b in briefs:
        land = next((l for l in reversed(lands) if l.get("brief_id") == b), None)
        task = tasks.get(b) or {}
        rows = by_brief.get(b, [])
        state, sha, ts, branch = "not landed", None, None, None
        if land:
            state = f"not landed ({land['outcome']})" if land.get("outcome") else "landed"; sha, ts, branch = land.get("merge_sha"), land.get("ts"), land.get("branch")
        elif task.get("state") == "landed":
            state, sha, ts, branch = "landed", task.get("landed_sha"), task.get("changed"), task.get("branch")
        elif any(r.get("landed") for r in rows):
            state = "landed (merge sha not recorded)"
        elif land is None and task.get("state") != "landed" and (got := _landed_after.landed_by_git(root, b, rows)):
            state, sha, ts, branch = "landed", got, None, None
        elif str(state).startswith("not landed") and (rep := _replay_landed(root, b, jobs, replays_lands)):
            state, sha, ts, branch = rep
        repo_name = next((r["repo_name"] for r in rows if r.get("repo_name")), "")
        live = next((l.get("live_ts") for l in reversed(lands) if l.get("brief_id") == b and l.get("live_ts")), None)
        row = {"brief_id": b, "state": state, "merge_sha": sha, "ts": ts, "branch": branch, "repo": repo_name}
        if live: row["live_ts"] = live
        for key in ("reverted_sha", "repaired_brief", "repaired_ts", "asked_again_ts"):
            if land and land.get(key): row[key] = land[key]
        if state.startswith("landed"):
            cost_rows = _brief_cost_rows(jobs, b)
            if cost_rows:
                known = [r for r in cost_rows if r.get("cost_usd") is not None]
                row["cost_usd"] = sum(r["cost_usd"] for r in known) if known else None
                tok = [r for r in cost_rows if r.get("tokens_in") is not None or r.get("tokens_out") is not None]
                row["tokens"] = sum((r.get("tokens_in") or 0) + (r.get("tokens_out") or 0) for r in tok) if tok else None
                row["unknown"] = len([r for r in cost_rows if r.get("cost_usd") is None and r.get("tokens_in") is None and r.get("tokens_out") is None])
        land_rows.append(row)
    landed_by_merge = {}
    for row in land_rows:
        if str(row.get("state") or "").startswith("landed") and row.get("merge_sha"):
            landed_by_merge.setdefault(row["merge_sha"], set()).add(row["brief_id"])
    land_rows = [row for row in land_rows
                 if not (str(row.get("state") or "").startswith("landed") and row.get("merge_sha")
                         and (replayed := _replay_brief_of(row["brief_id"])) in landed_by_merge.get(row["merge_sha"], ()))]
    commits, seen = [], set()
    for r in jobs:
        head, base = r.get("head_sha"), r.get("base_sha")
        if head and head != base and head not in seen:
            seen.add(head); commits.append({"job": r.get("job"), "brief_id": r.get("brief_id") or r.get("task"), "repo": r.get("repo_name"), "base_sha": base, "head_sha": head})
    tok_known = [r for r in jobs if r.get("tokens_in") is not None or r.get("tokens_out") is not None]
    cache_known = [r for r in jobs if r.get("tok_cache_read") is not None]
    cost_known = [r for r in jobs if r.get("cost_usd") is not None]
    calls_known = [r for r in jobs if r.get("tool_calls") is not None]
    queue_known = [r for r in jobs if r.get("wait_s") is not None]
    run_known = [r for r in jobs if r.get("dur_s") is not None]
    totals = {
        "attempts": len(jobs), "briefs": len(briefs),
        "tokens": sum((r.get("tokens_in") or 0) + (r.get("tokens_out") or 0) for r in tok_known), "tokens_unknown": len(jobs) - len(tok_known),
        "cache_tokens": sum(r.get("tok_cache_read") or 0 for r in cache_known), "cache_unknown": len(jobs) - len(cache_known),
        "tokens_est": sum(r.get("tokens_est") or 0 for r in jobs) or None,
        "cost_usd": sum(r.get("cost_usd") or 0.0 for r in cost_known), "cost_unknown": len(jobs) - len(cost_known),
        "tool_calls": sum(r.get("tool_calls") or 0 for r in calls_known), "tool_calls_unknown": len(jobs) - len(calls_known),
        "queue_s": sum(r.get("wait_s") or 0 for r in queue_known), "queue_unknown": len(jobs) - len(queue_known),
        "run_s": sum(r.get("dur_s") or 0 for r in run_known), "run_unknown": len(jobs) - len(run_known),
        "landed": sum(1 for l in land_rows if str(l.get("state")).startswith("landed")),
    }
    msg_rows, msg_latest, msg_reason = bus_messages(aid)
    return {"ask_id": aid, "jobs": jobs, "briefs": briefs, "commits": commits, "landing": land_rows, "lands": lands,
            "totals": totals, "repos": sorted({r["repo_name"] for r in jobs if r.get("repo_name")}),
            "messages": msg_rows, "messages_latest": msg_latest, "messages_missing": msg_reason,
            "join": {"ask_id": "jobs.ask_id", "job": "jobs.job"}}


def _seconds(x):
    return "-" if x is None else f"{int(round(float(x)))}s"


def _money(x):
    if x is None: return "?"
    text = f"{float(x):.6f}".rstrip("0").rstrip(".")
    return "$" + (text if text not in ("", "-0") else "0")


def _short(sha):
    return (sha or "-")[:10]


def _messages_line(data):
    """One text line: the ask's bus message count and latest 3, or what is wrong with the bus db."""
    reason = data.get("messages_missing")
    if reason: return f"messages: {reason}"
    msgs = data.get("messages_latest") or []
    bits = [f"{str(m.get('created_at') or '')[11:16] or '?'} {m.get('sender') or '?'}>{m.get('recipient') or '?'} {(m.get('summary') or '')[:80]}" for m in msgs]
    return "messages: " + f"{len(data.get('messages') or [])} bus messages" + (": " + " | ".join(bits) if bits else "")


def render_trace(data, job_limit=10):
    """Compact text form of trace_data; capped so even a large campaign stays within twenty lines."""
    jobs, totals = data["jobs"], data["totals"]
    if not jobs: return f"ask {data['ask_id']}: no jobs recorded\n" + _messages_line(data)
    kinds = collections.Counter((r.get("brief_type") or r.get("kind") or "job") for r in jobs)
    type_text = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()))
    repos = ", ".join(data["repos"]) or "unknown"
    lines = [f"ask {data['ask_id']}: {totals['attempts']} attempts, {totals['briefs']} briefs ({type_text}); repo {repos}; landed {totals['landed']}/{totals['briefs']}"]
    tok = str(totals["tokens"]) if totals["attempts"] != totals["tokens_unknown"] else "unknown"
    if totals["tokens_unknown"]: tok += f" ({totals['tokens_unknown']} unknown)"
    cache = str(totals["cache_tokens"]) if totals["attempts"] != totals["cache_unknown"] else "unknown"
    if totals["cache_unknown"]: cache += f" ({totals['cache_unknown']} unknown)"
    cost = _money(totals["cost_usd"]) if totals["attempts"] != totals["cost_unknown"] else "unknown"
    if totals["cost_unknown"]: cost += f" ({totals['cost_unknown']} unknown)"
    calls = str(totals["tool_calls"]) if totals["attempts"] != totals["tool_calls_unknown"] else "unknown"
    def stage(key, unknown_key):
        text = "unknown" if totals["attempts"] == totals[unknown_key] else _seconds(totals[key])
        return text + (f" ({totals[unknown_key]} unknown)" if totals[unknown_key] else "")
    bits = [f"tokens={tok}", f"cache={cache}", f"cost={cost}", f"tool_calls={calls}", f"queue_sum={stage('queue_s', 'queue_unknown')}", f"run_sum={stage('run_s', 'run_unknown')}"]
    if totals.get("tokens_est") is not None: bits.insert(3, f"tokens_est={totals['tokens_est']}")
    lines.append("totals: " + " ".join(bits))
    lines.append("jobs:")
    multi_repo = len(data["repos"]) > 1
    for r in jobs[:job_limit]:
        result = "unknown" if r.get("ok") is None else "ok" if r.get("ok") else "fail:" + (r.get("fail_cause") or "failed")
        if r.get("ok") and r.get("success") == 0: result += "/no-success"
        tokens = "?" if r.get("tokens_in") is None and r.get("tokens_out") is None else str((r.get("tokens_in") or 0) + (r.get("tokens_out") or 0))
        cache = "?" if r.get("tok_cache_read") is None else str(r.get("tok_cache_read"))
        typ = (r.get("brief_type") or r.get("kind") or ("review" if r["review"] else "job")) + (f"#{r['attempt_no']}" if r.get("attempt_no") else "")
        parts = [f"job={r['job']}", f"lane={r.get('lane') or '-'}", f"type={typ}", f"result={result}",
                 f"wait={_seconds(r.get('wait_s'))}", f"run={_seconds(r.get('dur_s'))}", f"tokens={tokens}", f"cache={cache}", f"cost={_money(r.get('cost_usd'))}",
                 f"calls={r.get('tool_calls') if r.get('tool_calls') is not None else '?'}", f"head={_short(r.get('head_sha'))}"]
        if r.get("verdict"): parts.append(f"verdict={r['verdict']}")
        if multi_repo: parts.append(f"repo={r.get('repo_name') or '-'}")
        if r.get("first_edit_ts"): parts.append("edit=" + str(r["first_edit_ts"])[11:16])
        if r.get("tests_started") or r.get("tests_ended"):
            parts.append("tests=" + str(r.get("tests_started") or "?")[11:16] + "-" + str(r.get("tests_ended") or "?")[11:16])
        if r.get("review_started") or r.get("review_ended"):
            parts.append("review=" + str(r.get("review_started") or "?")[11:16] + "-" + str(r.get("review_ended") or "?")[11:16])
        lines.append("  " + " ".join(parts))
    if len(jobs) > job_limit: lines.append(f"  ... {len(jobs) - job_limit} more attempts (use --json for all rows)")
    commit_bits = [f"{_short(c['head_sha'])}({c['job']}{('@' + c['repo']) if len(data['repos']) > 1 and c.get('repo') else ''})" for c in data["commits"]]
    more = f" +{len(commit_bits) - 6} more" if len(commit_bits) > 6 else ""
    lines.append("commits: " + ((", ".join(commit_bits[:6]) + more) if commit_bits else "none recorded"))
    land_bits = []
    for l in data["landing"]:
        if str(l["state"]).startswith("landed"):
            bit = f"{l['brief_id']} {l['state']} {_short(l.get('merge_sha'))}" + (f" at {l['ts']}" if l.get("ts") else "") + (f" live={str(l.get('live_ts'))[11:16]}" if l.get("live_ts") else "")
            if not l.get("reverted_sha") and ("cost_usd" in l or "tokens" in l):
                bit += f" cost={_money(l.get('cost_usd'))} tokens={l.get('tokens') if l.get('tokens') is not None else '?'}"
                if l.get("unknown"): bit += f" ({l['unknown']} unknown)"
            if l.get("reverted_sha"): bit += f" reverted={_short(l['reverted_sha'])}"
            if l.get("repaired_brief"): bit += f" repaired={l['repaired_brief']}" + (f"@{str(l['repaired_ts'])[5:16]}" if l.get("repaired_ts") else "")
            if l.get("asked_again_ts"): bit += f" asked_again={str(l['asked_again_ts'])[5:16]}"
            land_bits.append(bit)
        else:
            land_bits.append(f"{l['brief_id']} {l['state']}")
    more = f" +{len(land_bits) - 6} more" if len(land_bits) > 6 else ""
    lines.append("landing: " + ((", ".join(land_bits[:6]) + more) if land_bits else "none recorded"))
    lines.append(_messages_line(data))
    def _mn(key):
        got = [r[key] for r in jobs if r.get(key)]
        return min(got) if got else "-"
    def _mx(key):
        got = [r[key] for r in jobs if r.get(key)]
        return max(got) if got else "-"
    tests_a = _mn("tests_started"); tests_b = _mx("tests_ended")
    rev_a = _mn("review_started"); rev_b = _mx("review_ended")
    landed = [l.get("ts") for l in data["landing"] if str(l.get("state") or "").startswith("landed") and l.get("ts")]
    live = [l.get("live_ts") for l in data["landing"] if str(l.get("state") or "").startswith("landed") and l.get("live_ts")]
    def _hm(x):
        return str(x)[11:16] if x and str(x) != "-" else "-"
    def _span(a, b):
        return _hm(a) + "-" + _hm(b) if (a != "-" or b != "-") else "-"
    lines.append("stages: queued=" + _hm(_mn("queued")) + " started=" + _hm(_mn("started")) + " edit=" + _hm(_mn("first_edit_ts"))
                 + " tests=" + _span(tests_a, tests_b)
                 + " review=" + _span(rev_a, rev_b)
                 + " landed=" + _hm(min(landed) if landed else None) + " live=" + _hm(max(live) if live else None))
    return "\n".join(lines)


def trace_view(telemetry, ask, root=None, as_json=False):
    con = telemetry.connect()
    try: data = trace_data(con, ask, root=root)
    finally: con.close()
    if as_json: print(json.dumps(data, indent=2, sort_keys=True))
    else: print(render_trace(data))


def study_view(telemetry, days):
    """The token-usage study per UTC day from swarm_study."""
    days = days or 7; cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
    sql_view(telemetry, "study", "SELECT * FROM swarm_study WHERE day>=? ORDER BY day", (cutoff,))


def ab_view(telemetry, lane, lever_name, as_json=False):
    """On vs off for one lane lever over the last 24 h (lane any = all lanes)."""
    lever = LEVERS.get(lever_name, lever_name)
    all_lanes = lane in ("any", "all", "*")
    cols, rows = query_or_exit(telemetry, "ab", "SELECT value, model, models, jobs, ok_pct, med_tps, cost_per_ok, tokens_per_job FROM settings_summary WHERE win='24h' AND " + ("lever=?" if all_lanes else "lane=? AND lever=?") + " ORDER BY value='off', value, model", (lever,) if all_lanes else (lane, lever))
    arms, arms_cols = [], None
    if lever in ("frame", "surge"):
        col = "s.frame" if lever == "frame" else "CASE WHEN s.surge=1 THEN 'on' ELSE 'off' END"
        try: arms_cols, arms = telemetry.query("SELECT coalesce(nullif(" + col + ",''),'off') value, count(*) jobs, round(100.0*sum(j.ok)/max(1,count(*)),1) ok_pct, round(avg(coalesce(j.tokens_in,0)+coalesce(j.tokens_out,0))) tok_per_job, round(median(j.dur_s),1) med_s, round(100.0*sum(j.landed)/count(*),1) land_pct FROM job_settings s JOIN jobs j ON j.id=s.id WHERE " + ("" if all_lanes else "j.lane=? AND ") + "j.ended>=strftime('%Y-%m-%dT%H:%MZ','now','-24 hours') GROUP BY 1 ORDER BY value='off', value", () if all_lanes else (lane,))
        except Exception as e: arms = None; arms_cols = None; arms_err = f"{type(e).__name__}: {e}"
    if as_json:
        out = {"lane": lane, "lever": lever, "rows": [dict(zip(cols, r)) for r in rows]}
        if arms_cols is not None: out["arms"] = [dict(zip(arms_cols, r)) for r in arms]
        if lever in ("frame", "surge") and arms_cols is None and "arms_err" in locals(): out["arms_error"] = arms_err
        print(json.dumps(out)); return
    if not rows: print(f"{lane} {lever}: no settings rows in the last 24 h"); return
    _print_rows(["value", "model", "models", "jobs", "ok%", "tok/s", "cost/ok", "tok/job"], rows)
    off = next((r for r in rows if r[0] == "off"), None)
    if off:
        for r in (r for r in rows if r[0] != "off"):
            d = [f"{x - y:+.2f}" if isinstance(x, (int, float)) and isinstance(y, (int, float)) else "-" for x, y in ((r[4], off[4]), (r[5], off[5]), (r[6], off[6]))]; print(f"{r[0]} vs off: ok {d[0]} pt, tok/s {d[1]}, cost/ok {d[2]}")
    if lever in ("frame", "surge"):
        if arms_cols is not None: _print_rows(["arm", "jobs", "ok%", "tok/job", "med_s", "landed%"], arms, lambda v: str(v))
        elif "arms_err" in locals(): print(f"{lever} arms: {arms_err}")


def _iso_epoch(s):
    try: return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError): return None


def _fix_or_revert(telemetry, entries, cache=None):
    """Share of landed entries fixed or reverted within 24 h, from lands.merge_sha when git history is available; else None."""
    cache = {} if cache is None else cache
    if "lands" not in cache:
        try:
            con = telemetry.connect(ro=True)
            try: cache["lands"] = {r[0]: (r[1], r[2]) for r in con.execute("SELECT job_row_id, repo, merge_sha FROM lands WHERE coalesce(merge_sha,'')!=''")}
            finally: con.close()
        except Exception: return None
    by_repo = collections.defaultdict(list)
    for e in entries:
        if (hit := cache["lands"].get(e.get("rid"))) and hit[0] and hit[1]: by_repo[hit[0]].append(hit[1])
    if not by_repo: return None
    try:
        from swarm.addons import reports as _reports
        got = {"fixed": 0, "reverted": 0, "landed": 0}
        for repo, shas in by_repo.items():
            r = _reports.rework_counts(repo, shas, days=1, cache=cache)
            for k in got: got[k] += r.get(k, 0)
        return round((got["fixed"] + got["reverted"]) / got["landed"], 3) if got["landed"] else None
    except Exception: return None


def _mature_landed(entries, now):
    return [e["landed"] for e in entries if e.get("ended") is not None and now - e["ended"] >= MATURE_AFTER_S]


_REMOVED_TESTS = re.compile(r"removed test function\(s\):\s*([^;]+)")


def _unnamed_deletions(entry):
    """Count removed test functions reported for one entry (explicit receipt/hook count when present, else hook finding)."""
    if isinstance(entry.get("unnamed_test_deletions"), (int, float)) and not isinstance(entry.get("unnamed_test_deletions"), bool):
        return int(entry["unnamed_test_deletions"])
    h = (entry.get("hooks") or {}).get("tests_deleted_weakened")
    if not isinstance(h, dict): return 0
    for k in ("unnamed_test_deletions", "deletions", "removed"):
        v = h.get(k)
        if isinstance(v, bool): continue
        if isinstance(v, (int, float)): return int(v)
        if isinstance(v, list): return len(v)
    m = _REMOVED_TESTS.search(str(h.get("finding") or ""))
    return len([x for x in m.group(1).split(",") if x.strip()]) if m else 0


def _merged_diffs(telemetry, entries):
    """{rid: diff} for merged entries whose lands row names a repo and merge_sha."""
    try:
        con = telemetry.connect(ro=True)
        try: lands = {r[0]: (r[1], r[2]) for r in con.execute("SELECT job_row_id, repo, merge_sha FROM lands WHERE job_row_id IS NOT NULL AND coalesce(merge_sha,'')!=''")}
        finally: con.close()
    except Exception: return {}
    pairs, seen = [], set()
    for e in entries:
        hit = lands.get(e.get("rid"))
        if hit and hit[0] and hit[1] and (hit[0], hit[1]) not in seen: seen.add((hit[0], hit[1])); pairs.append((hit[0], hit[1]))
    def _diff(p):
        repo, sha = p
        try:
            r = subprocess.run(["git", "-C", repo, "diff", "--no-color", sha + "^", sha], capture_output=True, text=True, errors="replace")
            return r.stdout if r.returncode == 0 else ""
        except OSError: return ""
    cache = {}
    if pairs:   # one git diff per merged commit: run them together, the git call dominates
        with concurrent.futures.ThreadPoolExecutor(8) as ex:
            for p, d in zip(pairs, ex.map(_diff, pairs)): cache[p] = d
    out = {}
    for e in entries:
        hit = lands.get(e.get("rid"))
        if hit and (d := cache.get((hit[0], hit[1]))): out[e["rid"]] = d
    return out


def _merge_brief_text(root, job):
    """The brief that authorised a merged change: for rv/rv2 the reviewed build's brief, falling back to the job's own chain."""
    from swarm.core import notify as _notify
    job = str(job or "")
    chain = lambda x: re.sub(r"(?:-cont|-retry|-rq\d*)+$", "", x)
    base = chain(job)
    ids = [job, base]
    if m := re.match(r"rv\d*-(.+)$", job):
        target = m[1].removesuffix("-nodiff")
        ids = [target, chain(target), *ids]
    for tid in dict.fromkeys(ids):
        if tid and (text := _notify.brief_text(root, tid)): return text
    return ""


def _unnamed_test_deletions(root, entries, diffs, removed_names):
    """(rate, merged_jobs) from merged diffs, or None when no entry has one; briefs authorise removed test names."""
    merged = flagged = 0
    for e in entries:
        diff = diffs.get(e.get("rid"))
        if not diff: continue
        merged += 1
        brief = _merge_brief_text(root, e.get("job"))
        unnamed = [n for n in removed_names(diff) if not re.search(r"(?<![A-Za-z0-9_])" + re.escape(n) + r"(?![A-Za-z0-9_])", brief)]
        if unnamed: flagged += 1
    return ((round(flagged / merged, 3) if merged else None), merged) if merged else None


def _section(name, measure, entries, telemetry, flagged=None, now=None, cache=None):
    """One stats row: jobs, flagged/landed shares, 24 h fix-or-revert, fresh tokens and test deletions per merged job."""
    now = time.time() if now is None else now
    jobs = len(entries); landed = [e for e in entries if e["landed"]]
    mature = [e for e in entries if e.get("ended") is not None and now - e["ended"] >= MATURE_AFTER_S]
    mvals = [e["landed"] for e in mature]
    fresh = [e["fresh"] for e in landed]; fresh_point = round(sum(fresh) / len(fresh)) if fresh else None
    merged_jobs = len(landed)
    deletions = sum(_unnamed_deletions(e) for e in landed)
    flag = (lambda e: bool(flagged(e))) if flagged else (lambda e: False)
    return {"name": name, "measure": measure, "jobs": jobs, "merged_jobs": merged_jobs, "flagged": sum(1 for e in entries if flag(e)),
            "flagged_share": round(sum(1 for e in entries if flag(e)) / jobs, 3) if jobs else None, "landed_share": round(len(landed) / jobs, 3) if jobs else None,
            "fix_or_revert_24h": _fix_or_revert(telemetry, landed, cache) if landed else None,
            "fresh_tokens_per_landed_job": fresh_point, "mature_jobs": len(mature), "mature_landed_share": round(_share(mvals), 3) if mvals else None,
            "unnamed_test_deletions_per_merge": round(deletions / merged_jobs, 3) if merged_jobs else None,
            "landed_share_ci95": _bootstrap_share(mvals, f"{name}:landed"), "fresh_tokens_per_landed_job_ci95": _bootstrap_mean(fresh, f"{name}:fresh")}


def _receipt_record(text):
    """Parse one out/*.json receipt, or None: most are not job records, so only text carrying a task key is json-decoded."""
    if '"task"' not in text: return None
    try: rec = json.loads(text)
    except ValueError: return None
    return rec if isinstance(rec, dict) and "task" in rec else None


def _job_receipts(out_dir, cutoff):
    def _receipt(p):
        try:
            if cutoff is not None and p.stat().st_mtime < cutoff - 6 * 3600: return None   # a receipt is never written before its job ended (0 of 4,115 on 26 Dec); 6 h of slack
            return _receipt_record(p.read_text())
        except (OSError, ValueError): return None
    paths = sorted(out_dir.glob("*.json")) if out_dir.is_dir() else []
    with concurrent.futures.ThreadPoolExecutor(8) as ex:   # out/ holds tens of thousands of files: read them together
        for rec in ex.map(_receipt, paths):
            if rec is not None:
                yield rec


def _since_epoch(since):
    """Unix epoch for an ISO date or timestamp (naive means UTC); '' / None means no cutoff."""
    if not since: return None
    t = str(since).strip()
    if t.endswith("Z"): t = t[:-1] + "+00:00"
    try: d = dt.datetime.fromisoformat(t)
    except ValueError: raise ValueError(f"--since {since!r} must be YYYY-MM-DD or an ISO timestamp")
    if d.tzinfo is None: d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def _window_scope(window, lane, since=None):
    if since:
        cutoff = _since_epoch(since)
    else:
        ago = {"24h": dt.timedelta(hours=24), "7d": dt.timedelta(days=7)}.get(window)
        cutoff = (dt.datetime.now(dt.timezone.utc) - ago).timestamp() if ago else None
    lane_want = lane if lane not in (None, "any", "all", "*") else None
    return cutoff, lane_want


def _receipt_rows(out_dir, by_job, cutoff, lane_want, keep=None):
    rows = []
    for rec in _job_receipts(out_dir, cutoff):
        if keep and not keep(rec): continue
        job, ln = str(rec.get("task") or ""), str(rec.get("lane") or "")
        if lane_want and ln != lane_want: continue
        row = by_job.get((job, ln)) or {}
        ended = _iso_epoch(row.get("ended") or rec.get("end"))
        if cutoff is not None and (ended is None or ended < cutoff): continue
        rows.append((rec, job, ln, row, ended))
    return rows


def hooks_stats(telemetry, window="24h", lane=None, since=None):
    """Per-check and per-template-version sections read from job receipts (out/<job>.json) joined to telemetry jobs; since (ISO date/timestamp) overrides the window."""
    from swarm.hooks import load_checks
    root = pathlib.Path(telemetry.ROOT); out_dir = root / "out"
    try:
        con = telemetry.connect(ro=True)
        try: rows = con.execute("SELECT id, job, lane, ended, coalesce(landed,0), tok_in_fresh, tok_output FROM jobs ORDER BY ended").fetchall()
        finally: con.close()
    except Exception: rows = []
    by_job = {}
    for rid, job, ln, ended, landed, tf, to in rows: by_job[(job, ln)] = dict(rid=rid, ended=ended, landed=bool(landed), fresh=(tf or 0) + (to or 0))
    cutoff, lane_want = _window_scope(window, lane, since)
    entries = []
    for rec, job, ln, row, ended in _receipt_rows(out_dir, by_job, cutoff, lane_want):
        entries.append(dict(job=job, lane=ln, rid=row.get("rid"), ended=ended, landed=bool(row.get("landed", 0)), fresh=row.get("fresh", 0), hooks=rec.get("hooks") or {},
                            unnamed_test_deletions=rec.get("unnamed_test_deletions", (rec.get("tests") or {}).get("deleted") if isinstance(rec.get("tests"), dict) else None),
                            frame=rec.get("frame") or "", templates=rec.get("templates") or {}))
    now, cache = time.time(), {}
    checks_meta, checks = load_checks(), []
    for meta in checks_meta:
        name = meta["name"]; ents = [e for e in entries if isinstance(e["hooks"], dict) and name in e["hooks"]]
        sec = _section(name, meta["measure"], ents, telemetry, flagged=lambda e, n=name: e["hooks"][n].get("status") == "flagged", now=now, cache=cache)
        sec["errors"] = sum(1 for e in ents if e["hooks"][name].get("status") == "error")
        checks.append(sec)
    arms = collections.defaultdict(list)
    for e in entries:
        names = ([e["frame"]] if e["frame"] else []) + [v for v in (e["templates"] or {}).values() if v]
        for arm in dict.fromkeys(names): arms[arm].append(e)
    diffs = _merged_diffs(telemetry, entries)
    removed_names = next((getattr(m.get("module"), "removed_test_names", None) for m in checks_meta
                          if m["name"] == "tests_deleted_weakened"), None)
    cfg = _prompt.conf(); measure = {}
    for slot, ent in [*((cfg.get("templates") or {}).items()), *((cfg.get("frames") or {}).items())]:
        if not isinstance(ent, dict): continue
        base = ent.get("name") or slot; nxt = ent.get("next") if isinstance(ent.get("next"), dict) else {}
        for ver in (ent.get("version"), nxt.get("version", ent.get("version"))):
            if not ver: continue
            arm = _prompt._versioned(base, ver)
            measure.setdefault(arm, ent.get("measure") or "")
    templates = []
    for arm in sorted(set(arms) | set(measure)):
        ents = arms.get(arm, [])
        sec = _section(arm, measure.get(arm, ""), ents, telemetry, flagged=lambda e: any(isinstance(v, dict) and v.get("status") == "flagged" for v in (e["hooks"] or {}).values()), now=now, cache=cache)
        if arm.endswith("@2") and (base := arm[:-2] + "@1") in arms:
            a, b = _mature_landed(arms[arm], now), _mature_landed(arms[base], now)
            if a and b: sec["diff_vs_1"] = {"landed_share": round(_share(a) - _share(b), 3), "landed_share_ci95": _bootstrap_diff(a, b, f"{arm}:diff")}
        if removed_names and (got := _unnamed_test_deletions(root, ents, diffs, removed_names)) is not None:
            sec["unnamed_test_deletions_per_merge"], sec["merged_jobs"] = got
        templates.append(sec)
    return checks, templates


def _preflight_base(job):
    """The build base a pre-flight arm receipt or its review/retry belongs to."""
    job = str(job or "")
    strip = lambda x: re.sub(r"(?:-cont|-retry|-rq\d*|-again\d*|-r\d+)+$", "", x)
    job = strip(job)
    if m := re.match(r"rv\d*-(.+)$", job):
        job = strip(m.group(1).removesuffix("-nodiff"))
    return job


def preflight_stats(telemetry, window="24h", lane=None, since=None):
    """Per pre-flight arm: jobs, landed, fresh tokens per landed job (reviews and retries in the same base counted), failures by check, repairs that worked; since (ISO date/timestamp) overrides the window."""
    root = pathlib.Path(telemetry.ROOT); out_dir = root / "out"
    try:
        con = telemetry.connect(ro=True)
        try: rows = con.execute("SELECT id, job, lane, ended, coalesce(landed,0), coalesce(tok_in_fresh,0)+coalesce(tok_output,0) FROM jobs ORDER BY ended").fetchall()
        finally: con.close()
    except Exception: rows = []
    by_job = {}
    for rid, job, ln, ended, landed, fresh in rows: by_job[(job, ln)] = dict(rid=rid, ended=ended, landed=bool(landed), fresh=fresh)
    cutoff, lane_want = _window_scope(window, lane, since)
    entries = []
    keep = lambda rec: isinstance(rec.get("preflight"), dict) and rec["preflight"].get("arm") in ("on", "control")
    for rec, job, ln, row, ended in _receipt_rows(out_dir, by_job, cutoff, lane_want, keep=keep):
        pf, arm = rec["preflight"], rec["preflight"]["arm"]
        tok = rec.get("tokens") if isinstance(rec.get("tokens"), dict) else {}
        entries.append(dict(job=job, lane=ln, rid=row.get("rid"), ended=ended, landed=bool(row.get("landed", 0)),
                            fresh=row.get("fresh", (tok.get("fresh") or 0) + (tok.get("output") or 0)), pf=pf, arm=arm))
    base_arm = {}
    for e in entries:
        base = _preflight_base(e["job"])
        if base: base_arm.setdefault(base, e["arm"])
    tokens = {"on": 0, "control": 0}; seen_bases = {"on": set(), "control": set()}
    for _rid, job, ln, ended, _landed, fresh in rows:
        if lane_want and ln != lane_want: continue
        if cutoff is not None:
            ep = _iso_epoch(ended)
            if ep is None or ep < cutoff: continue
        arm = base_arm.get(_preflight_base(job))
        if arm:
            tokens[arm] += fresh or 0; seen_bases[arm].add(_preflight_base(job))
    out = {}
    for arm in ("on", "control"):
        ents = [e for e in entries if e["arm"] == arm]
        landed = sum(1 for e in ents if e["landed"])
        tok = tokens[arm]
        if not seen_bases[arm]:
            tok = sum((e["fresh"] or 0) for e in ents)
        failures = collections.Counter()
        for e in ents:
            for check in e["pf"].get("failed") or []:
                if check: failures[str(check)] += 1
        out[arm] = {"jobs": len(ents), "landed": landed,
                    "fresh_tokens_per_landed_job": round(tok / landed) if landed else None,
                    "failures": dict(sorted(failures.items())), "failures_by_check": dict(sorted(failures.items())),
                    "repairs_worked": sum(1 for e in ents if e["pf"].get("repaired"))}
    return out


def stats_view(telemetry, sumcols, window, lane, lever, since=None):
    """The article numbers as one JSON object: settings_summary rows plus finished attempts split by result; since (ISO date/timestamp) filters check receipts."""
    cond, args = [], []
    for col, v in (("win", None if window == "all" else window), ("lane", lane), ("lever", LEVERS.get(lever, lever))):
        if v: cond.append(col + "=?"); args.append(v)
    cols, rows = query_or_exit(telemetry, "stats", "SELECT " + ", ".join(sumcols) + " FROM settings_summary" + (" WHERE " + " AND ".join(cond) if cond else "")
                               + " ORDER BY win, lane, lever, value, model", args)
    out = {"window": window, "rows": [dict(zip(cols, r)) for r in rows]}
    try:
        w = window if window in ("24h", "48h", "7d") else "24h"
        cols2, rows2 = telemetry.query("SELECT grouping, jobs, covered_jobs, setup_s_per_brief, tokens_per_landed_brief, box_share_pct, coverage_pct FROM v_box_group WHERE win=?", (w,))
        out["box_group"] = [dict(zip(cols2, r)) for r in rows2]
    except Exception as e:
        out["box_group_error"] = f"{type(e).__name__}: {e}"
    if not lever:
        try: out["results"] = telemetry.results(window, lane=lane)
        except Exception as e: out["results"] = {"error": f"{type(e).__name__}: {e}"}
        try: out["success_by_day"] = telemetry.success_by_day(lane=lane, days=7)
        except Exception as e: out["success_by_day"] = {"error": f"{type(e).__name__}: {e}"}
        try: out["checks"], out["templates"] = hooks_stats(telemetry, window, lane, since)
        except Exception as e: out["checks"], out["templates"], out["hooks_error"] = [], [], f"{type(e).__name__}: {e}"
        try: out["preflight"] = preflight_stats(telemetry, window, lane, since)
        except Exception as e: out["preflight"] = {"error": f"{type(e).__name__}: {e}"}
    print(json.dumps(out))


def fails_view(telemetry, root, submitter, cause, limit, as_json=False):
    """Recent failures with cause, blame, detail and brief_head."""
    old = telemetry.ROOT; telemetry.ROOT = root
    try:
        cols, rows = query_or_exit(telemetry, "fails", "SELECT ts, lane, job, submitter, cause, blame, detail, brief_head FROM failures WHERE (? IS NULL OR submitter=?) AND (? IS NULL OR cause=?) AND (? IS NOT NULL OR NOT (cause IS 'restart_stopped' OR (cause IS 'stopped_requeued' AND blame IS 'restart'))) ORDER BY ts DESC, job LIMIT ?", (submitter, submitter, cause, cause, cause, limit))
    finally: telemetry.ROOT = old
    cell = lambda v: re.sub(r"\s+", " ", "" if v is None else str(v)).strip()
    if as_json: print(json.dumps([dict(zip(cols, map(cell, r))) for r in rows]))
    else: _print_rows(cols, rows, cell)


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
    try: tmp = f.with_name(f.name + f".{os.getpid()}.tmp"); tmp.write_text(json.dumps({"at": time.time(), "warnings": warns})); os.replace(tmp, f)
    except OSError: pass
    return warns


# what the submitter is told to change, per reason a brief bounces (`swarm lint-brief`, `swarm add`)
BRIEF_FIX = {"review_id_collision": "rename the review id or review that job in its repo", "cwd_missing": "line 1 must be cwd: /an/absolute/dir that exists (create it or fix the path)", "brief_too_large": "shorten it: repeated context goes to a file referenced by path, or pin a lane with a bigger brief_max", "unreadable_host_path": "move the data under cwd, or use a normal private lane (a where: host private job sees only its cwd)",
             "no_check": "name the one narrow check to run and the file it must produce", "missing_output": "name the output with paths: or collect:, or make the change commit a diff",
             "bad_id": "use an id matching ^[a-z0-9][a-z0-9._-]{2,80}$ with no '--'", "duplicate": "use a new id; queue, taken or done already holds this id",
             "empty_task": "write the task: what to change and the check to run", "bad_format": "first two lines: cwd: /absolute/dir then lane: any|NAME", "vague_pin": "use lane: any, or a lane that exists"}
