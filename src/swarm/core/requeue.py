"""Requeue lost work: class terminal STATUS rows over a window, reconcile them against the landed ledger, live queue files and later ok rows,
rebuild a missing brief and queue one continuation through `swarm add`."""

import bisect, collections, datetime as dt, functools, os, pathlib, re, subprocess, sys, tempfile, time

ROOT = routing = lp = rebase = None


class _Hooks(dict):
    def __getitem__(self, key):
        if key in ("ROOT", "routing", "lp", "rebase") and (val := globals().get(key)) is not None:
            return val
        return super().__getitem__(key)


_HOOKS = _Hooks()
DROP_CLASSES = ("fail", "skipped", "noop", "nowork", "stopped", "killed", "dropped-conflict", "deleted-queue-file", "bounced")
KILL_RE = re.compile(r"rc=(?:-(?:9|15)|137)\b")
CONFLICT_RE = re.compile(r"conflict", re.I)
BRANCH_RE = re.compile(r"(?im)\bbranch(?:\s+named)?\s+((?:refs/heads/)?(?:lane|duet|land|train)/[A-Za-z0-9][\w./-]*|[A-Za-z][\w.-]*(?:-[\w.-]+)+)")
BRANCH_TOKEN_RE = re.compile(r"\b(?:lane|duet|land|train)/[A-Za-z0-9][\w./-]*")
VALID_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
PLACES = ("queue", "taken", "done", "queue-parked", "queue-rejected", "queue-merged")
TERMINAL = frozenset("ok noop no_work skipped dropped split split-done stopped oom quota outage landed land-ready claimed bad brief".split(" "))


def _status(root):
    return _HOOKS["history"].status_file(root)


def base(tid):
    return _HOOKS["campaign"].base(tid)


def classify(row):
    """The drop class of one STATUS-like row, or '' for a non-drop row."""
    if len(row) < 4:
        return ""
    state, detail = row[3], "\t".join(row[4:])
    if state == "bad brief":
        return "bounced"
    if state == "skipped":
        return "skipped" if detail.startswith("no-change on this base before") else ""
    if state == "stopped":
        return "" if detail.startswith("cancelled:") else "stopped"
    if state == "dropped-conflict" or state.startswith("fail") and CONFLICT_RE.search(detail):
        return "dropped-conflict"
    if state.startswith("fail"):
        return "killed" if KILL_RE.search(state) else "fail"
    return {"noop": "noop", "no_work": "nowork", "oom": "killed", "deleted queue file": "deleted-queue-file"}.get(state, "")


def terminal(row):
    return len(row) > 3 and (row[3] in TERMINAL or row[3].startswith(("fail", "ok ", "ok\t")))


def status_events(root, days, now=None):
    """Status rows inside the window. Dated rows are exact; old HH:MMZ rows use history.ages' anchored walk-back."""
    root = pathlib.Path(root)
    now = now or dt.datetime.now(dt.timezone.utc)
    sr = _HOOKS["sr"]
    rows = [
        r.cells + [""] * (7 - len(r.cells))
        for r in _HOOKS["history"].rows(_status(root))
        if len(r.cells) > 3 and (sr.ts_epoch(r.cells[0]) is not None or sr.ts_minute(r.cells[0]) is not None) and r.lane not in ("host", "go")
    ]
    if not rows:
        return [], now
    return (
        [
            {"ordinal": i, "time": now.timestamp() - age * 60, "row": row, "source": "status"}
            for i, (row, age) in enumerate(zip(rows, _HOOKS["history"].ages(rows, now)))
            if age <= days * 24 * 60
        ],
        now,
    )


def bounce_reason(text):
    """The named reason from a BRIEFS.tsv bounce line: 'cause: detail', never just the opaque 'bad brief'."""
    t = re.sub(r"\s+", " ", text or "").strip()
    if m := re.search(r"bounced \(([^)]+)\)(?::\s*(.+?))?\s*--\s*fix:", t):
        cause, detail = m[1], (m[2] or "").strip()
        return f"{cause}: {detail}" if detail and detail not in ("bad brief", cause) else f"{cause}: no reason recorded"
    return t or "bounced: no reason recorded"


def rejected_reason(p):
    """Why a queue-rejected copy would bounce now: its brief's named reason, else an honest 'no reason recorded'."""
    try:
        text = p.read_text(errors="replace")
    except OSError:
        return "queue-rejected copy: unreadable"
    return f"queue-rejected copy: {why}" if (why := _HOOKS["brief_reason"].header_reason(text)) else "queue-rejected copy: no reason recorded"


def bounce_events(root, days, now, status_bases):
    """Bounced briefs recorded only in BRIEFS.tsv or queue-rejected/ (ops brief_bounces and swarm.bounce both write there)."""
    root = pathlib.Path(root)
    cutoff = now.timestamp() - days * 86400
    out, seen = [], set(status_bases)
    sr = _HOOKS["sr"]
    try:
        lines = (root / "BRIEFS.tsv").read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        f = line.split("\t")
        if len(f) > 3 and f[1] == "bounced" and (ep := sr.ts_epoch(f[0])) and ep >= cutoff and base(f[2]) not in seen:
            seen.add(base(f[2]))
            out.append({"ordinal": 10**8 + len(out), "time": float(ep), "row": [f[0], "-", f[2], "bad brief", bounce_reason(f[3])], "source": "briefs"})
    rejected = root / "queue-rejected"
    for p in sorted(rejected.glob("*.md")) if rejected.is_dir() else []:
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if mt >= cutoff and base(p.stem) not in seen:
            seen.add(base(p.stem))
            row = [time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(mt)), "-", p.stem, "bad brief", rejected_reason(p)]
            out.append({"ordinal": 10**8 + len(out), "time": mt, "row": row, "source": "queue-rejected"})
    return out


def read_briefs(root):
    return _HOOKS["campaign"].briefs_in(root, PLACES, keep_last=False)


def by_base(briefs):
    out = collections.defaultdict(list)
    for tid, rec in briefs.items():
        out[base(tid)].append(rec)
    return out


def branch_names(rec):
    if not rec:
        return set()
    out = set()
    if rec["header"].get("branch"):
        out.add(rec["header"]["branch"])
    out.update(m[1] for m in BRANCH_RE.finditer(rec["text"]))
    out.update(BRANCH_TOKEN_RE.findall(rec["text"]))
    return out


def review_target(bid):
    """The build id a standard rv-/rv2- brief reviews (campaign.py's rv naming)."""
    for pref in ("rv2-", "rv-"):
        if bid.startswith(pref):
            return bid[len(pref) :]
    return ""


def _rec_repo(rec, cache=None):
    if not rec or not (cwd := rec.get("header", {}).get("cwd", "")):
        return ""
    key = ("repo", cwd)
    if cache is not None and key in cache:
        return cache[key]
    out = git_text(cwd, "rev-parse", "--show-toplevel")
    repo = os.path.realpath(out) if out else ""
    if cache is not None:
        cache[key] = repo
    return repo


def _repo_refs(repo, cache):
    key = ("refs", repo)
    if key not in cache:
        cache[key] = set(_HOOKS["lp"].lane_tips(repo))
    return cache[key]


def is_landed(bid, rec, landed=None, root=None, cache=None):
    """True only when a candidate branch itself passes landed_proof; the landed ledger is just the old hint set."""
    lp = _HOOKS["lp"]
    root = root or _HOOKS["ROOT"]
    branches = {f"lane/{bid}-swarm", f"lane/{bid}-train"}
    if target := review_target(bid):
        branches.update((f"lane/{target}-swarm", f"lane/{target}-train"))
    for n in branch_names(rec):
        x = _branch_name(n)
        if not x.startswith("lane/") and "/" not in x and x.endswith(("-swarm", "-train")):
            x = "lane/" + x
        if x.startswith("lane/"):
            branches.add(x)
    cache = {} if cache is None else cache
    repo = _rec_repo(rec, cache)
    if not repo:
        return False
    key = ("main", repo)
    if key not in cache:
        cache[key] = _HOOKS["rebase"].default_branch(repo)
    if not (main := cache[key]):
        return False
    refs = _repo_refs(repo, cache)
    status_file = _status(root)
    for br in sorted(branches):
        if br.removeprefix("refs/heads/") not in refs:
            continue
        key = ("proof", repo, br, main, str(status_file))
        if key not in cache:
            cache[key] = lp.landed_proof(repo, br, main, status_file=status_file)[0]
        if cache[key]:
            return True
    return False


def active_file(recs):
    return next((r for r in recs if r["place"] in ("queue", "taken")), None)


def source_record(bid, job, recs):
    exact = {r["id"]: r for r in recs}
    if job in exact:
        return exact[job]
    if bid in exact:
        return exact[bid]
    rest = sorted((r for r in recs if r["place"] in ("done", "queue-parked", "queue-rejected")), key=lambda r: r["mtime"], reverse=True)
    return rest[0] if rest else None


def deliberate_drop_after(events, candidate):
    return any(
        ev["seq"] > candidate["seq"] and len(ev["row"]) > 3 and base(ev["row"][2]) == base(candidate["row"][2]) and ev["row"][3] == "dropped" for ev in events
    )


def superseded_ids(root):
    """Brief ids whose branch dropped.tsv records as superseded-by a different job: replaced, not lost."""
    out = set()
    for cells in _HOOKS["lstate"].tsv_rows(pathlib.Path(root) / "dropped.tsv"):
        br, why, succ = (cells + ["", "", ""])[:3]
        if (m := re.match(r"(?:lane|held)/(.+)-(?:swarm|train)$", br)) and why.startswith("superseded-by:") and base(succ) != base(m[1]):
            out.add(base(m[1]))
    return out


def sandbox_series(tid):
    """(prefix, n) of a sandbox retry series like name-sbx3-date; an unnumbered -sbx is attempt 1."""
    tid = base(tid)
    return (m[1], int(m[2] or 1)) if (m := re.match(r"(.*)-sbx(?:(\d+))?(?=-|$)", tid)) else ("", 0)


@functools.lru_cache(maxsize=200000)
def successor_job(bid, job):
    """True when job names the same work in one of the swarm's successor conventions."""
    job_base = base(job)
    if bid in _successor_keys(job_base):
        return True
    mine, n = sandbox_series(bid)
    other, m = sandbox_series(job_base)
    return bool(mine and other == mine and m > n)


def batch_covered(recs, briefs):
    """A queue-merged rb brief whose branch is named in a queued/taken/done rbb batch for the same repo."""
    for rec in recs:
        if rec["place"] != "queue-merged":
            continue
        cwd = os.path.realpath(rec["header"].get("cwd", ""))
        branches = branch_names(rec)
        if not cwd or not branches:
            continue
        for tid, other in briefs.items():
            if not tid.startswith("rbb-") or other["place"] not in ("queue", "taken", "done"):
                continue
            if os.path.realpath(other["header"].get("cwd", "")) == cwd and any(br in other["text"] for br in branches):
                return True
    return False


def _successor_keys(job_base):
    parts = job_base.split("-")
    keys = {job_base} | {"-".join(parts[i:]) for i in range(1, len(parts))}
    if job_base.endswith("c") and len(job_base) > 1 and re.match(r"\d", job_base[-2]):
        keys.add(job_base[:-1] + "b")
    return keys


def _ok_successor_index(events):
    keys, by_n = {}, collections.defaultdict(dict)
    for ev in events:
        row = ev["row"]
        if len(row) <= 3 or not row[3].startswith("ok"):
            continue
        jb, seq = base(row[2]), ev["seq"]
        for k in _successor_keys(jb):
            keys[k] = max(keys.get(k, -1), seq)
        prefix, n = sandbox_series(jb)
        if prefix:
            by_n[prefix][n] = max(by_n[prefix].get(n, -1), seq)
    sb = {}
    for prefix, vals in by_n.items():
        ms, suff, top = [], [], -1
        for n in sorted(vals, reverse=True):
            top = max(top, vals[n])
            ms.append(n)
            suff.append(top)
        sb[prefix] = (ms[::-1], suff[::-1])
    return keys, sb


def _successor_ok(bid, after, keys, sandbox):
    if keys.get(bid, -1) > after:
        return True
    prefix, n = sandbox_series(bid)
    if prefix in sandbox:
        ms, suff = sandbox[prefix]
        i = bisect.bisect_right(ms, n)
        return i < len(ms) and suff[i] > after
    return False


def _active_successor_index(active_ids):
    keys, sandbox = set(), {}
    for tid in active_ids:
        jb = base(tid)
        keys.update(_successor_keys(jb) - {jb})
        prefix, n = sandbox_series(jb)
        if prefix:
            sandbox[prefix] = max(sandbox.get(prefix, 0), n)
    return keys, sandbox


def _active_successor_seen(bid, keys, sandbox):
    prefix, n = sandbox_series(bid)
    return bid in keys or bool(prefix and sandbox.get(prefix, 0) > n)


def _brief_successor_index(briefs):
    keys, sandbox = collections.defaultdict(list), collections.defaultdict(list)
    for tid in briefs:
        jb = base(tid)
        for k in _successor_keys(jb):
            keys[k].append(tid)
        prefix, n = sandbox_series(jb)
        if prefix:
            sandbox[prefix].append((n, tid))
    return keys, sandbox


def _successor_candidates(bid, keys, sandbox):
    prefix, n = sandbox_series(bid)
    out = list(keys.get(bid, ()))
    if prefix:
        out += [tid for m, tid in sandbox.get(prefix, ()) if m > n]
    return [tid for tid in dict.fromkeys(out) if tid != bid]


def scan(root=None, days=7, now=None):
    """One row per canonical brief id whose last unreconciled close in the window is a drop class."""
    root = pathlib.Path(root or _HOOKS["ROOT"])
    events, now = status_events(root, days, now)
    events.extend(bounce_events(root, days, now, {base(ev["row"][2]) for ev in events if len(ev["row"]) > 3 and ev["row"][3] == "bad brief"}))
    events.sort(key=lambda ev: (ev["time"], ev["ordinal"]))
    for seq, ev in enumerate(events):
        ev["seq"] = seq
    briefs = read_briefs(root)
    brief_map = by_base(briefs)
    replaced = superseded_ids(root)
    groups = collections.defaultdict(list)
    for ev in events:
        if len(ev["row"]) > 3 and ev["row"][2] != "-":
            groups[base(ev["row"][2])].append(ev)
    ok_keys, ok_sandbox = _ok_successor_index(events)
    active_keys, active_sandbox = _active_successor_index([tid for tid, rec in briefs.items() if rec["place"] in ("queue", "taken")])
    succ_keys, succ_sandbox = _brief_successor_index(dict.fromkeys([*briefs, *(ev["row"][2] for ev in events if len(ev["row"]) > 2 and ev["row"][2] != "-")]))
    landed_cache, rows = {}, []
    for bid, evs in sorted(groups.items()):
        if not VALID_ID_RE.fullmatch(bid) or "--" in bid or bid in replaced:
            continue
        recs = brief_map.get(bid, [])
        classed = [(ev, cls) for ev in evs if (cls := classify(ev["row"]))]
        last_ev = evs[-1]
        if not recs and not terminal(last_ev["row"]):
            deleted = dict(last_ev)
            row = list(last_ev["row"])
            row[3], row[4:] = "deleted queue file", ["brief file missing from queue, taken, done, parked, rejected"]
            deleted["row"] = row
            if not classed or last_ev["seq"] > classed[-1][0]["seq"]:
                classed.append((deleted, "deleted-queue-file"))
        if not classed:
            continue
        cand, cls = classed[-1]
        if deliberate_drop_after(evs, cand):
            continue
        rec = source_record(bid, cand["row"][2], recs)
        if not rec and (target := review_target(bid)) and target in briefs:
            rec = briefs[target]
        later_ok = any(len(ev["row"]) > 3 and ev["seq"] > cand["seq"] and ev["row"][3].startswith("ok") for ev in evs)
        landed_ok = is_landed(bid, rec, root=root, cache=landed_cache)
        if not landed_ok:
            for s in _successor_candidates(bid, succ_keys, succ_sandbox):
                srec = briefs.get(s)
                if not (srec and srec["header"].get("cwd")):
                    srec = rec
                if is_landed(s, srec, root=root, cache=landed_cache):
                    landed_ok = True
                    break
        disposition = (
            "landed"
            if landed_ok
            else "requeued"
            if (
                active_file(recs)
                or batch_covered(recs, briefs)
                or _active_successor_seen(bid, active_keys, active_sandbox)
                or later_ok
                or _successor_ok(bid, cand["seq"], ok_keys, ok_sandbox)
            )
            else "needs-requeue"
        )
        rows.append(
            {
                "brief": bid,
                "class": cls,
                "disposition": disposition,
                "row": "\t".join(str(x) for x in cand["row"]).rstrip("\t"),
                "job": cand["row"][2],
                "lane": cand["row"][1],
                "time": cand["time"],
                "source": cand.get("source", "status"),
            }
        )
    return sorted(rows, key=lambda r: r["time"], reverse=True)


def _branch_name(n):
    return (n or "").strip().strip(".,;:()'\"`[]{}").removeprefix("refs/heads/")


def repo_candidates(conf):
    """Existing repo checkouts named in the config, longest basename first (workspace-relative or absolute)."""
    R = (conf or {}).get("repos") or {}
    ws = os.path.expanduser(str(R.get("workspace", "") or ""))
    out = []

    def add(p):
        if not isinstance(p, str) or not p.strip():
            return
        p = os.path.expanduser(p.strip())
        p = p if os.path.isabs(p) else os.path.join(ws, p)
        p = os.path.realpath(p)
        if os.path.isdir(p) and p not in out:
            out.append(p)

    for key in ("safe", "public", "private", "extra_private"):
        vals = R.get(key) or []
        for x in [vals] if isinstance(vals, str) else vals:
            add(x)
    return sorted(out, key=lambda p: len(os.path.basename(p)), reverse=True)


def git_text(repo, *args):
    return _HOOKS["lstate"].git_text(repo, *args)


def fill_rebuild(bid, conf):
    """Rebuild a standing fill.py sweep brief from its kind/repo/round id; the template is the source of truth."""
    kind = bid.split("-", 1)[0]
    try:
        fill = _HOOKS["fill"]()
    except Exception:
        return ""
    if kind not in fill.KIND or "-" not in bid:
        return ""
    rest = bid[len(kind) + 1 :]
    for repo in repo_candidates(conf):
        if re.fullmatch(re.escape(os.path.basename(repo.rstrip("/"))) + r"(?:-[rt]\d+[a-z]?)*(?:-\d{4}[a-z]?)?", rest):
            return f"cwd: {repo}\nlane: any\nparallel: yes\n{fill.KIND[kind]}{fill.TAIL}"
    return ""


def hamster_rebuild(bid, conf):
    """Rebuild hamster-rv-<repo>-<sha>: the id names the repo and commit, and git still has the diff."""
    if not bid.startswith("hamster-rv-"):
        return ""
    slug, sep, sha = bid[len("hamster-rv-") :].rpartition("-")
    if not sep or not re.fullmatch(r"[0-9a-f]{7,12}", sha):
        return ""
    for repo in repo_candidates(conf):
        if os.path.basename(repo.rstrip("/")) != slug or not _HOOKS["lp"]._rev(repo, sha):
            continue
        subject = git_text(repo, "log", "-1", "--format=%s", sha) or "landed commit"
        if diff := git_text(repo, "show", "--format=", "--patch", "--find-renames", sha):
            return (
                f"cwd: {repo}\nlane: any\nReview this small landed commit from {slug} ({sha}): {subject}.\n"
                "Answer with real defects only (wrong logic, data loss, leaks, broken error paths): file, line, why, and how to show it fails. "
                "Skip style. You cannot run code; reason from the diff.\n\nDIFF:\n" + diff
            )
    return ""


def rv_branch_rebuild(bid, conf):
    """Rebuild a standard rv brief when its target lane branch still exists but its temporary worktree/brief file is gone."""
    if not (target := review_target(bid)):
        return ""
    branch = f"lane/{target}-swarm"
    for repo in repo_candidates(conf):
        if not git_text(repo, "rev-parse", "--verify", "-q", branch):
            continue
        main = _HOOKS["rebase"].default_branch(repo)
        base = git_text(repo, "merge-base", branch, main) if main else ""
        if base:
            return (
                f"cwd: {repo}\nlane: any\nbranch: {branch}\nIndependent review of commits {base[:10]}..HEAD in this repo. "
                + _HOOKS["sr"].requirements_flag(repo, base, branch)
                + _HOOKS["sr"].RV_ASK
            )
    return ""


def reconstructed_text(bid, conf):
    """High-confidence text for a missing brief, only when the id itself plus repo evidence determines it."""
    return fill_rebuild(bid, conf) or hamster_rebuild(bid, conf) or rv_branch_rebuild(bid, conf)


def repair_legacy(text):
    """Mechanically repair the common legacy frontmatter shape: --- headers --- then 'Repo /path' in the body."""
    if len(lines := (text or "").splitlines()) > 2 and lines[0].strip() == "---":
        try:
            return _HOOKS["claim"].normalize_text(text)
        except Exception:
            pass
    return text


def _header_span(lines):
    head, seen, i = [], set(), 0
    while i < len(lines):
        m = re.match(r"(\w+):[ \t]*(.*)", lines[i])
        if not m or m[1] not in _HOOKS["campaign"].KNOWN or m[1] in seen:
            break
        head.append((m[1], m[2].strip()))
        seen.add(m[1])
        i += 1
    return head, i


def normalize_header_order(text):
    """Legacy briefs sometimes put tier/priority before cwd; swarm requires cwd then lane first. Reorder only complete headers."""
    lines = (text or "").splitlines()
    head, i = _header_span(lines)
    keys = [k for k, _ in head]
    if "cwd" not in keys or "lane" not in keys or keys[:2] == ["cwd", "lane"]:
        return text
    ordered = [x for k in ("cwd", "lane") for x in head if x[0] == k] + [x for x in head if x[0] not in ("cwd", "lane")]
    return "".join(f"{k}: {v}\n" for k, v in ordered) + "\n".join(lines[i:]).rstrip("\n") + "\n"


def pin_lane(text, lane):
    lines = (text or "").splitlines()
    head, _i = _header_span(lines)
    keys = [k for k, _ in head]
    if "lane" in keys:
        lines[keys.index("lane")] = f"lane: {lane}"
    elif "cwd" in keys:
        lines.insert(keys.index("cwd") + 1, f"lane: {lane}")
    else:
        return text
    return "\n".join(lines) + ("\n" if text.endswith(("\n", "\r")) else "")


def requeue_text(text, row, new_lane):
    text = normalize_header_order(pin_lane(repair_legacy(text), new_lane))
    if row["class"] == "noop":
        text = _HOOKS["routing"].retry_brief(text, new_lane, row.get("lane") or "")
    note = re.sub(r"\s+", " ", f"Drop audit: previous attempt {row['job']} ended {row['class']} on {row.get('lane') or 'unknown'}; requeued off that lane.")[
        :240
    ]
    lines = text.rstrip("\n").splitlines()
    while lines and lines[-1].startswith("Drop audit:"):
        lines.pop()
    return "\n".join(lines) + "\n" + note + "\n"


def known_ids(root):
    """Ids swarm add itself treats as taken: queue, taken, done. Rejected copies and old STATUS rows do not block a retry id."""
    root = pathlib.Path(root)
    return {p.stem for d in ("queue", "taken", "done") if (root / d).is_dir() for p in (root / d).glob("*.md")}


def next_cont_id(seed, taken):
    tid = seed + "-cont"
    while tid in taken:
        tid += "-cont"
    return tid


def default_add(root, file, tid):
    r = subprocess.run(
        [sys.executable, str(_HOOKS["tool"]("swarm", root)), "add", str(file), "--id", tid],
        capture_output=True,
        text=True,
        env=dict(os.environ, SWARM_UV_RUN="1"),
        stdin=subprocess.DEVNULL,
    )
    return r.returncode, (r.stdout + r.stderr).strip()


def requeue_needs(rows, root=None, conf=None, dry=True, add=None):
    """Queue one -cont for every needs-requeue row through `swarm add`, pinned away from the lane named in its last row."""
    root = pathlib.Path(root or _HOOKS["ROOT"])
    conf = conf or _HOOKS["routing"].load()
    add = add or default_add
    briefs = read_briefs(root)
    brief_map = by_base(briefs)
    taken_ids = known_ids(root)
    active_bases = collections.defaultdict(set)
    for tid, rec in briefs.items():
        if rec["place"] in ("queue", "taken"):
            active_bases[base(tid)].add(tid)
    results = []

    def rebuilt_rec(row):
        if not (text := reconstructed_text(row["brief"], conf)):
            return None
        return {"id": row["job"], "place": "rebuilt", "text": text, "header": _HOOKS["campaign"].header(text), "mtime": 0}

    for row in rows:
        if row["disposition"] != "needs-requeue":
            continue
        bid, prev_lane = row["brief"], row.get("lane") or ""
        if active := sorted(active_bases.get(base(bid), ())):
            results.append((bid, "active", f"already active as {active[0]}"))
            continue
        rec = source_record(bid, row["job"], brief_map.get(bid, []))
        if rec and (cwd := rec["header"].get("cwd", "")) and not os.path.isdir(os.path.expanduser(cwd)):
            fixed = _HOOKS["brief_reason"].repair_cwd(rec["text"], rec["id"], conf)
            if fixed != rec["text"]:
                rec = {**rec, "text": fixed, "header": _HOOKS["campaign"].header(fixed)}
            elif not (rec := rebuilt_rec(row)):
                results.append((bid, "rejected", f"stale cwd {cwd}; not requeued"))
                continue
        rec = rec or rebuilt_rec(row)
        if not rec:
            results.append((bid, "missing", "no brief file to requeue"))
            continue
        new_lane = (rec["header"].get("lane") or "any") if prev_lane in ("", "-") else _HOOKS["routing"].retry_lane(conf, prev_lane, ())
        if not new_lane or (prev_lane not in ("", "-") and new_lane == prev_lane):
            results.append((bid, "no-lane", "no different build lane"))
            continue
        seed = rec["id"] if rec["place"] in ("done", "queue-parked", "queue-rejected") else row["job"]
        tid = next_cont_id(seed, taken_ids)
        text = requeue_text(rec["text"], row, new_lane)
        if dry:
            results.append((bid, "dry", f"would queue {tid} on {new_lane}"))
            rc, out = 0, "queued"
        else:
            with tempfile.TemporaryDirectory() as d:
                f = pathlib.Path(d) / f"{tid}.md"
                f.write_text(text)
                rc, out = add(root, f, tid)
        if rc:
            results.append((bid, "rejected", f"{tid} on {new_lane}: {out[-220:]}"))
        else:
            taken_ids.add(tid)
            active_bases[base(bid)].add(tid)
            results.append(
                (
                    bid,
                    "dry" if dry else "queued",
                    f"would queue {tid} on {new_lane}" if dry else f"{tid} on {new_lane}: {out.splitlines()[-1] if out else 'queued'}",
                )
            )
    return results


def action_lines(results):
    return [f"{bid}: {state} {detail}" for bid, state, detail in results]
