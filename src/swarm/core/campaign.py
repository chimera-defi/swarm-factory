"""Campaign view over briefs carrying `campaign: ID` (or an ASKS row id): report, landing plan and reconcile.
What it may not import arrives in _CAMPAIGN_HOOKS, set by swarm.cli."""
import json, os, pathlib, re, shutil, subprocess, tempfile

from swarm.core.paths import ROOT, fit_id  # noqa: F401 (swarm.cli and the tests set it here)
from swarm.core.queue import CHAIN, _asks_cells, asks_table_file, base  # noqa: F401 (CHAIN is read by its callers)

_CAMPAIGN_HOOKS = {}   # {lp, routing, sr, brief, history, land_ready, merge_train}: set by swarm.cli


class _HookLookup:
    """A campaign hook: the queue module's own global (so a monkeypatched campaign.X reaches it) else _CAMPAIGN_HOOKS."""
    def __getattr__(self, name):
        if name in globals(): return globals()[name]
        if name in _CAMPAIGN_HOOKS: return _CAMPAIGN_HOOKS[name]
        raise AttributeError(name)


_Hooks = _HookLookup()

def owner(tid, mem):
    """The campaign member an attempt belongs to: its -cont/-retry base, or the job it was split from (split-<b>, <b>-s1, <b>-s2)."""
    b = base(tid)
    return b if b in mem else base(re.sub(r"^split-|-s[12]$", "", b))


def header(text):
    return _Hooks.brief.parse_headers(text)[0]


def norm_id(s):
    return re.sub(r"(?i)^asks?[-_ #]*", "", (s or "").strip())


def asks_row_id(cid):
    m = re.match(r"(?i)^(?:asks?[-_ #]*)?(\d+[a-z]?)$", (cid or "").strip())
    return m[1] if m else None


def read(p):
    try: return pathlib.Path(p).read_text(errors="replace")
    except OSError: return ""


def briefs_in(root, places, keep_last):
    root = pathlib.Path(root or _Hooks.ROOT)
    out = {}
    for d in places:
        for p in sorted((root / d).glob("*.md")) if (root / d).is_dir() else []:
            try: mtime = p.stat().st_mtime
            except OSError: continue
            text = read(p)
            rec = {"id": p.stem, "place": d, "header": header(text), "text": text, "mtime": mtime}
            if keep_last: out[p.stem] = rec
            else: out.setdefault(p.stem, rec)
    return out


def briefs(root=None):
    return briefs_in(root, ("done", "queue", "queue-parked", "taken"), keep_last=True)   # a live brief outranks its done/ namesake: a requeue reuses the id


def brief_of(tid, root=None, bs=None):
    bs = bs if bs is not None else briefs(root)
    return bs.get(tid) or bs.get(base(tid))


def brief_campaign(tid, root=None):
    """The campaign one job's notice waits for: the header its asker wrote, not one filled in from the text (campaign_from:). Read from its own brief file: briefs() reads every brief, and done_push asks this once per finished job."""
    root = pathlib.Path(root or _Hooks.ROOT)
    for t in dict.fromkeys((tid, base(tid))):
        for d in ("taken", "queue-parked", "queue", "done"):   # the reverse of briefs(), which keeps the last place it saw an id
            if t and (p := root / d / f"{t}.md").is_file(): h = header(read(p)); return None if h.get("campaign_from") else h.get("campaign") or None
    return None


_ASK_MENTION = re.compile(r"\bASKS?[ _#:-]*(?:row[ ]*)?#?(\d+[a-z]?)\b")   # capitals only: "ask 2 questions" names no row
_ASK_BY = re.compile(r"(?i)^asks?[-_ #:]*(\d+[a-z]?)$")


def _resolver(h):
    """A merge-train resolver's brief: the ASKS ids in its text come from the commits it quotes, so they never name its campaign (fb-8de15c)."""
    return (h.get("by") or "").strip().lower().split(":", 1)[0] == "merge_train"


def auto_campaign(tid, h, text):
    """Campaign id to fill when a brief names none: a --by value like asks-<id>, a bf-<id> job id, or the first ASKS/ASK id in the text; else ''. A merge-train resolver's brief is never filled: it quotes other people's commits (fb-8de15c)."""
    if (h.get("campaign") or "").strip(): return ""
    if _resolver(h): return ""
    if m := _ASK_BY.match((h.get("by") or "").strip()): return m[1]
    if m := re.match(r"(?i)^bf-(\d+[a-z]?)(?:-|$)", tid or ""): return m[1]
    m = _ASK_MENTION.search(text or "")
    return m[1] if m else ""


def ask_warning(tid, h, text):
    """Warning when a brief names no ask at all: no campaign: header, no bf-<id> job id and no ASKS <id> mention; review ids are skipped."""
    if re.match(r"^rv\d?-|^rvb-", tid or ""): return ""
    if (h.get("campaign") or "").strip(): return ""
    if re.match(r"(?i)^bf-\d+", tid or ""): return ""
    if re.search(r"(?i)\bASKS?\s*(?:row\s*)?#?\d+\b", text or ""): return ""
    return "warning: brief names no ask; add campaign: <ASKS id> (or name bf-<id> / ASKS <id>)"


def _matches(cid, tid, h, text):
    target, camp = norm_id(cid), norm_id(h.get("campaign"))
    if camp and camp.lower() == target.lower(): return True
    rid = asks_row_id(cid)
    return bool(rid and (re.match(rf"(?i)^bf-{re.escape(rid)}(?:-|$)", tid) or not _resolver(h) and re.search(rf"(?i)\bASKS?\s*(?:row\s*)?#?{re.escape(rid)}\b", text)))


_SETTINGS = {}   # out/ dir -> {file name: ((ctime_ns, mtime_ns, size), (job, campaign) or None)}: the runner scans at every finished job, and records rarely change


def _setting_campaign(p):
    """(base job, campaign) a job's settings record names, else None."""
    text = read(p)
    if not re.search(r'"campaign"\s*:\s*"', text): return None   # most of the 12,000 records name none: skip the parse
    try: rec = json.loads(text)
    except ValueError: return None
    return (base(rec["job"]), str(rec["campaign"])) if isinstance(rec, dict) and rec.get("campaign") and rec.get("job") else None


def _settings_campaigns(root):
    d = pathlib.Path(root or _Hooks.ROOT) / "out"
    old, now = _SETTINGS.get(str(d), {}), {}
    try: files = list(os.scandir(d))
    except OSError: files = []
    for e in files:
        if not e.name.endswith(".json"): continue
        try: st = e.stat()
        except OSError: continue
        at = (st.st_ctime_ns, st.st_mtime_ns, st.st_size); had = old.get(e.name)
        now[e.name] = had if had and had[0] == at else (at, _setting_campaign(e.path))
    _SETTINGS[str(d)] = now
    return dict(c for _, c in now.values() if c)


def scan(root=None):
    """One read of every brief and stored job setting, for a caller that asks about several campaigns."""
    return briefs(root), _settings_campaigns(root)


def members(cid, root=None, bs=None, settings=None):
    """Base job ids of a campaign: briefs with campaign: ID, bf-<ASKS row> ids, ASKS/row mentions, or a stored job setting (continuation/retry siblings collapse to the same base job)."""
    root = pathlib.Path(root or _Hooks.ROOT)
    bs = bs if bs is not None else briefs(root)
    ids = {base(tid) for tid, b in bs.items() if _matches(cid, tid, b["header"], b["text"])}
    target = norm_id(cid).lower()
    ids.update(bid for bid, camp in (_settings_campaigns(root) if settings is None else settings).items() if norm_id(camp).lower() == target)
    return sorted(i for i in ids if i)


def pending(cid, root=None, bs=None, settings=None):
    """Base ids of campaign briefs still queued, running or parked (including -cont/-retry attempts and split halves)."""
    bs = bs if bs is not None else briefs(root)
    mem = set(members(cid, root, bs, settings))
    return {owner(tid, mem) for tid, b in bs.items() if b["place"] in ("queue", "taken", "queue-parked")} & mem


def asks_rows(asks=None):
    p = pathlib.Path(asks or asks_table_file(_Hooks.ROOT))
    return {c[0]: {"id": c[0], "cells": c, "state": c[5] if len(c) > 5 else "", "text": c[2] if len(c) > 2 else ""}
            for c in _asks_cells(read(p)) if c and re.fullmatch(r"\d+[a-z]?", c[0])}


def status(root=None):
    root = pathlib.Path(root or _Hooks.ROOT)
    rows, last = {}, {}
    for row in _Hooks.history.rows(_Hooks.sr.status_file(root)):   # file order: the last row for a base wins
        if row.job_id == "-": continue
        c = list(row.cells)
        rows[row.job_id] = c; last[base(row.job_id)] = c
    return rows, last


def landed(root=None):
    return _Hooks.lp.landed_set(root or _Hooks.ROOT)


def git(d, *a, timeout=120):
    """Skip absent checkouts and return stripped output on success."""
    if not d: return ""
    from swarm.core.landing import state as landing_state
    r = landing_state.git_proc(d, *a, text=True, timeout=timeout, unavailable=subprocess.CompletedProcess(a, 124, "", "git unavailable"))
    return r.stdout.strip() if r.returncode == 0 else ""


def repo_of(h, tid=None, root=None):
    root = pathlib.Path(root or _Hooks.ROOT)
    cands = []
    if h and h.get("cwd"): cands.append(h["cwd"])
    if tid:
        cands.append(str(root / "work" / base(tid))); cands.append(str(root / "work" / tid))
    for c in cands:
        if not c or not os.path.isdir(c): continue
        top = git(c, "rev-parse", "--show-toplevel")
        if not top: continue
        common = git(c, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if common and os.path.basename(common.rstrip("/")) == ".git": return str(pathlib.Path(common).parent)
        return top
    return ""


def main_branch(repo):
    for b in ("main", "master"):
        if git(repo, "rev-parse", "--verify", "-q", b): return b
    return ""


def branch_of(tid, h):
    return (h or {}).get("branch") or f"lane/{base(tid)}-swarm"


def verdict_of(root, prefix, tid):
    out = []
    for f in sorted((pathlib.Path(root) / "out").glob(f"{prefix}-{tid}.*.log")):
        v = _Hooks.land_ready.parse_verdict(read(f))
        if v: out.append(v)
    return ",".join(out) or "none"


def _resolve_branch(repo, branch):
    """Resolve branch (including archived lane refs) and verify it exists in repo, else ''."""
    br = _Hooks.lp.lane_ref(repo, branch) or branch   # archived lanes resolve too
    return br if git(repo, "rev-parse", "--verify", "-q", br) else ""


def rv_info(repo, base_id, work_branch):
    """(reviewed tip short sha, rv branch, rv branch tip short sha): merge-base(work, lane/rv-<id>-swarm), the commit reviewed."""
    for pref in ("rv", "rv2"):
        rb = f"lane/{pref}-{base_id}-swarm"
        if not (ref := _Hooks.lp.lane_ref(repo, rb)): continue
        rb, work_branch = ref.removeprefix("refs/heads/"), (_Hooks.lp.lane_ref(repo, work_branch) or work_branch).removeprefix("refs/heads/")
        rsha = git(repo, "rev-parse", "--short", rb)
        if git(repo, "rev-parse", "--verify", "-q", work_branch):
            mb = git(repo, "merge-base", work_branch, rb)
            if mb and (mbs := git(repo, "rev-parse", "--short", mb)): return mbs, rb, rsha
        return rsha, rb, rsha
    return "-", None, None


def ahead_behind(repo, main, branch):
    if not main or not (branch := _resolve_branch(repo, branch)): return None, None
    out = git(repo, "rev-list", "--left-right", "--count", f"{main}...{branch}")
    if not out: return None, None
    p = out.split()
    return (int(p[1]) if len(p) > 1 else None), (int(p[0]) if p else None)


def changed_files(repo, main, branch):
    if not main or not (branch := _resolve_branch(repo, branch)): return []
    return [f for f in git(repo, "diff", "--name-only", f"{main}...{branch}").splitlines() if f]


def test_result(root, info, row, h, branch):
    state = row[3] if row and len(row) > 3 else ""
    detail = row[4] if row and len(row) > 4 else ""
    check = (h or {}).get("check")
    for tag in ("check_failed", "missing_output"):
        if tag in state or tag in detail: return f"fail {tag}"
    if check: return f"pass ({check})" if state == "ok" else "not run"
    out_dir = pathlib.Path(root) / "out"
    lane = row[1] if row and len(row) > 1 else ""
    exact = out_dir / f"{info['id']}.{lane}.log" if lane else None
    logs = [exact] if exact and exact.exists() else sorted(out_dir.glob(f"{info['id']}.*.log"))
    hits = [s[:100] for f in logs for line in read(f).splitlines()
            if (s := line.strip()) and re.search(r"(?i)\b(test|tests|pytest|passed|failed|ok test_)\b", s)
            and re.search(r"(?i)\b(pass|passed|fail|failed|ok|rc=0|rc=1)\b", s)]
    return hits[-1] if hits else "not recorded"


def row_view(cid, tid, bs, rows, last, landed_set, root):
    b = brief_of(tid, root, bs)
    h = b["header"] if b else {}
    row = last.get(tid) or rows.get(tid)
    place = b["place"] if b else None
    state = row[3] if row else ({"queue": "queued", "queue-parked": "queued", "taken": "running", "done": "done"}.get(place, "unknown"))
    lane = (row[1] if row and len(row) > 1 and row[1] != "-" else (h.get("lane") or "-"))
    eff = row[2] if row and row[2] else tid   # the latest attempt of the chain ran under its own id, branch and log
    repo = repo_of(h, tid, root)
    branch = branch_of(tid, h)
    if eff != tid and git(repo, "rev-parse", "--verify", "-q", own := f"lane/{eff}-swarm"): branch = own
    main = main_branch(repo)
    ahead, behind = ahead_behind(repo, main, branch) if repo else (None, None)
    ids = dict.fromkeys((eff, tid))
    verdict = ",".join(v for p in ("rv", "rv2") if (v := next((x for i in ids if (x := verdict_of(root, p, i)) != "none"), None))) or "none"
    tip, rb, rsha = next((r for i in ids if repo and (r := rv_info(repo, i, branch))[0] != "-"), ("-", None, None))
    test = test_result(root, {"id": eff}, row, h, branch)
    is_landed = branch in landed_set
    missing = [k for k, miss in (
        ("ok", state != "ok"),
        ("branch", ahead in (None, 0)),
        ("verdict", verdict == "none"),
        ("rv", tip == "-"),
        ("test", test in ("not recorded", "not run") or test.startswith("fail")),
        ("landed", not is_landed),
    ) if miss]
    return {"id": tid, "base": base(tid), "state": state, "lane": lane, "verdict": verdict, "rv_tip": tip,
            "rv_branch": rb, "rv_sha": rsha, "branch": branch, "ahead": ahead, "behind": behind,
            "test": test, "landed": is_landed, "missing": missing, "repo": repo, "main": main,
            "files": changed_files(repo, main, branch) if repo else [], "row": row, "brief": b}


def _campaign_views(cid, root):
    """Collect briefs, status, landed set, members and row_views for one campaign."""
    root = pathlib.Path(root or _Hooks.ROOT)
    bs = briefs(root); rows, last = status(root); land = landed(root); mem = members(cid, root, bs)
    return root, bs, rows, last, mem, [row_view(cid, tid, bs, rows, last, land, root) for tid in mem]


def report(cid, root=None, asks=None, out=print):
    _, _, _, _, mem, views = _campaign_views(cid, root)
    rid = asks_row_id(cid)
    if rid and (ar := asks_rows(asks).get(rid)): out(f"asks {rid}: {(ar['state'] or '-')[:160]}")
    if not mem:
        out(f"campaign {cid}: no briefs (add header 'campaign: {cid}'" + (f", or bf-{rid}-* for an ASKS row" if rid else "") + ")")
        return []
    out(f"campaign {cid}: {len(mem)} job(s)")
    for v in views:
        ab = f"ahead={v['ahead']} behind={v['behind']}" if v["ahead"] is not None else "ahead=- behind=-"
        out(f"  {v['id']} state={v['state']} lane={v['lane']} verdict={v['verdict']} rv_tip={v['rv_tip']} branch={v['branch']} {ab} "
            f"test={v['test']} landed={'yes' if v['landed'] else 'no'} missing={','.join(v['missing']) or '-'}")
    return views


def _test_cmd(repo, wt, main, tests):
    if not isinstance(tests, dict): tests = {}   # no configured command (a string path or None): pick from the touched files instead
    return _Hooks.merge_train._tests_for(repo, pathlib.Path(wt), main, "HEAD", tests, pathlib.Path(repo).name)


def _g(d, *a, timeout=900):
    try: r = subprocess.run(["git", "-c", "user.name=swarm-campaign", "-c", "user.email=swarm@localhost", "-C", str(d), *a], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e: return 124, str(e)
    return r.returncode, (r.stdout + r.stderr).strip()


def plan(cid, root=None, asks=None, tests=None, out=print, runner=None):
    _, _, _, _, _, views = _campaign_views(cid, root)
    out(f"campaign {cid} landing plan: {len(views)} job(s)")
    if not views: return {"order": [], "merged": 0, "conflicts": [], "test": "none"}
    by_repo = {}
    for v in views:
        if v["repo"]: by_repo.setdefault(v["repo"], []).append(v)
        else: out(f"  {v['id']}: no repo/branch (skip)")
    summary = {"order": [], "merged": 0, "conflicts": [], "test": "none"}
    for repo, items in sorted(by_repo.items()):
        main = items[0]["main"] or main_branch(repo)
        out(f"repo {pathlib.Path(repo).name}:")
        for v in items:
            tip = v["rv_tip"] if v["rv_tip"] != "-" else "none"
            rv = f" reviewed_tip={tip}" + (f" ({v['rv_branch']})" if v["rv_branch"] else "")
            out(f"  {v['id']} branch={v['branch']} rv={rv} files={','.join(v['files']) or '-'}")
        def order_key(v):
            c = v["row"]; ep = None
            if c:
                try: ep = _Hooks.sr.row_stamp(c)[0]
                except Exception: ep = None
            b = v["brief"]
            return (ep if ep is not None else (b["mtime"] if b else 0), v["id"])
        ordered = sorted(items, key=order_key)
        edges = [(a["id"], b["id"], ov) for i, a in enumerate(ordered) for b in ordered[i + 1:]
                 if (ov := sorted(set(a["files"]) & set(b["files"])))]
        for a, b, ov in edges: out(f"  dependency: {a} -> {b} (overlap {', '.join(ov)})")
        if not edges: out("  dependency: none (no overlapping files)")
        out("  order: " + " -> ".join(v["id"] for v in ordered))
        summary["order"] += [v["id"] for v in ordered]
        wt = tempfile.mkdtemp(prefix="campaign-plan-")
        pathlib.Path(wt).rmdir()
        rc, o = _g(repo, "worktree", "add", "-q", "--detach", wt, main or "HEAD")
        if rc:
            out(f"  merge: FAIL worktree add: {o[-120:]}")
            summary["test"] = "not run (worktree add failed)"
            continue
        merged, conflicts = [], []
        try:
            for v in ordered:
                if not (br := _resolve_branch(wt, v["branch"])):
                    conflicts.append((v["id"], "branch missing")); continue
                if _g(wt, "merge-base", "--is-ancestor", br, "HEAD")[0] == 0:
                    merged.append(v["id"]); continue
                rc, o = _g(wt, "merge", "--no-ff", "-q", "-m", f"campaign plan merge {br}", br)
                if rc:
                    files = [f for f in git(wt, "diff", "--name-only", "--diff-filter=U").splitlines() if f]
                    _g(wt, "merge", "--abort")
                    conflicts.append((v["id"], "conflict" + (f" ({','.join(files)})" if files else "")))
                else: merged.append(v["id"])
            summary["merged"] += len(merged)
            out(f"  merge: dry-run merged {len(merged)}/{len(ordered)}" + (f"; conflicts: " + ", ".join(f"{i} ({w})" for i, w in conflicts) if conflicts else "; conflicts: none"))
            summary["conflicts"] += [{"id": i, "why": w} for i, w in conflicts]
            cmd = _test_cmd(repo, wt, main, tests) if merged else ""
            if cmd:
                try:
                    r = runner(cmd, wt) if runner else subprocess.run(cmd, shell=True, cwd=wt, capture_output=True, text=True, timeout=900)
                    tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
                    res = ("pass" if r.returncode == 0 else f"FAIL rc={r.returncode}") + (f" ({tail[-1][:120]})" if tail else "")
                except subprocess.TimeoutExpired: res = "FAIL timeout 900 s"
                out(f"  test: {res} [{cmd}]"); summary["test"] = res
            else:
                out("  test: not run (" + ("no merges" if not merged else "no touched tests") + ")"); summary["test"] = "not run"
        finally:
            _g(repo, "worktree", "remove", "--force", wt); shutil.rmtree(wt, ignore_errors=True)
    return summary


def reconcile(cid, root=None, asks=None, out=print):
    """Dry-run diff of expected vs actual briefs, dropped/prematurely closed work and follow-up briefs to add. Writes nothing."""
    root, bs, rows, last, expected, views = _campaign_views(cid, root)
    rid = asks_row_id(cid)
    ar = asks_rows(asks).get(rid) if rid else None
    out(f"campaign {cid} reconcile (dry-run):")
    if rid and ar: out(f"  asks {rid}: {(ar['state'] or '-')[:160]}")
    actual_set = set(last) | {owner(tid, expected) for tid in rows}
    actual = [t for t in expected if t in actual_set]
    missing_ids = [t for t in expected if t not in actual_set]
    is_open = bool(rid and ar and re.search(r"(?i)\bOPEN\b", ar["state"]))
    out(f"  expected briefs: {', '.join(expected) or 'none'}")
    out(f"  actual briefs:   {', '.join(actual) or 'none'}")
    out(f"  diff: missing=[{', '.join(missing_ids)}] unexpected=[]")
    if is_open and not expected:
        out(f"  diff: asks row {rid} is OPEN with no campaign brief (expected a brief for row {rid})")
    pend = pending(cid, root, bs)
    rv_bases = {base(t) for t in bs}
    dropped, premature, followups = [], [], []
    for v in views:
        tid, st, row = v["id"], v["state"], v["row"]
        detail = row[4] if row and len(row) > 4 else ""
        pending_sib = tid in pend
        if st == "dropped":
            dropped.append(f"{tid} ({detail or 'dropped'})")
            if not pending_sib: followups.append((fit_id("", tid, "-cont"), f"re-queue dropped campaign work ({detail or 'dropped'})"))
        elif (is_noop := st in ("noop", "no_work", "no-change") or (st == "ok" and (not detail or detail.startswith(("no-change", "commits=0"))))) or st.startswith("fail") or st in ("stopped", "stuck"):
            if not v["landed"]:
                premature.append(f"{tid} ({st}: {detail or 'no commits'})" if is_noop else f"{tid} ({st}: {detail[:80]})")
                if not pending_sib:
                    followups.append((fit_id("", tid, "-cont"), f"continue {tid}: closed {st} without landed work" if is_noop else f"continue {tid} after {st} (not landed)"))
        elif row is None and b_untraced(v["brief"]):
            premature.append(f"{tid} (done with no STATUS row)")
            followups.append((fit_id("", tid, "-cont"), f"trace/re-run {tid}: done without a STATUS receipt"))
        rv_id = fit_id("rv-", tid)
        if v["verdict"] == "none" and rv_id not in rv_bases:
            if v["landed"]: followups.append((rv_id, f"review landed branch {v['branch']} (no rv verdict)"))
            elif not pending_sib and v["ahead"] and v["ahead"] > 0:
                followups.append((rv_id, f"review {v['branch']} ({v['ahead']} ahead, no rv verdict)"))
    for tid in missing_ids:
        followups.append((tid, f"missing receipt for campaign {cid}: brief queued, taken or done with no STATUS row"))
    out(f"  dropped: {', '.join(dropped) or 'none'}")
    out(f"  prematurely closed: {', '.join(premature) or 'none'}")
    seen = set()
    for fid, why in followups:
        if fid in seen: continue
        seen.add(fid); out(f"  follow-up brief to add: {fid}: {why}")
    if not followups: out("  follow-up briefs to add: none")
    if is_open and views and all(v["landed"] for v in views):
        out(f"  follow-up: close ASKS row {rid} with a checked receipt (all campaign work landed)")
    return {"expected": expected, "actual": actual, "dropped": dropped, "premature": premature, "followups": followups}


def b_untraced(b):
    return bool(b and b["place"] == "done")
