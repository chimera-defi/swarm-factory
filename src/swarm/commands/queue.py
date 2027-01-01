"""Queue verbs: brief intake and lint, queue edits, job views, drops, asks, research, campaigns and feedback."""
import logging
import re

_AUTO_BY = frozenset(("groom", "groom-unreviewed", "merge_train", "merge-train", "swarm", "swarm-intake", "swarm-ops", "systemd"))


def db_path(root=None):
    """The unified telemetry db path (cmd_quota_pulse reads it)."""
    return _telemetry.db_path(root)


def session_taken(name):
    """A crss session of this name exists now; False when crss cannot say."""
    try:
        r = subprocess.run([CRSS, "ls", "--json"], capture_output=True, text=True, timeout=30)
        return any(s.get("name") == name for s in json.loads(r.stdout))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return False


def problems(text, tid):
    """Why this brief would not run as written ([] when it is fine): shared by add and lint-brief."""
    L = load()["lanes"]
    h, body = header(text)
    at = tid.startswith("rv") and h.get("commit") and (rvrepo := (h.get("repo") or "").strip()) and pathlib.Path(rvrepo).is_dir()   # an rv brief outlives its worktree
    err = _brief.problems(text)
    if at:
        err = [why for why in err if not why.startswith(brief_reason.CWD_NOT_DIR)]
    if (h.get("repo") or h.get("commit")) and not tid.startswith("rv"): err.append("repo: and commit: are for rv-* briefs only")
    for x in re.split(r"[,\s]+", h.get("after", "")):
        if x and not known_job(x) and not (ROOT / "queue-merged" / f"{x}.md").exists(): err.append(f"after: no job {x}; add it first")
    if h.get("lane", "any").strip() not in {*L, "any"}: err.append(f"lane {h.get('lane')!r} unknown (known: any, {', '.join(L)})")
    if h.get("frame") not in (None, "none"):
        from swarm.core import prompt as frames
        if frames.frame_of("build", h.get("frame")) is None: err.append(f"frame {h.get('frame')!r} unknown (none, or a frame name/kind)")
    if h.get("session") and not brief_reason.session_reason(h["session"]) and session_taken(h["session"]):
        err.append(f"session {h['session']!r} already exists, so its spawn would fail: session: names a NEW session for this job (to name yourself as submitter use by:)")
    if (e := id_err(tid)): err.append(e)
    return err


def brief_limit(lane, lanes=None):
    """A lane's brief byte limit from routing lanes.<lane>.brief_max, else 0 (no limit)."""
    try:
        L = (lanes if lanes is not None else load()["lanes"]).get(lane, {})
        return int(_settings.lane(L, "brief_max"))
    except (TypeError, ValueError): return 0


def brief_note(kind, bid, detail="", root=None):
    """Append one BRIEFS.tsv row for the status counts; only beside a live queue, never in a bare checkout."""
    root = pathlib.Path(root or ROOT)
    if not (root / "queue").is_dir(): return
    row = "\t".join((time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), kind, bid, re.sub(r"\s+", " ", detail)[:160]))
    try:
        with open(root / "BRIEFS.tsv", "a") as fh: fh.write(row + "\n")
    except OSError: pass


def post_bus(summary, key, to="unknown", sender="swarm-intake"):
    """One bus line (tests stub this)."""
    return recipient.post_bus(summary, key, to=to, sender=sender)


def submitter_for(tid, text=""):
    """Mailbox for a brief's bounce: job_submitters, source: line or repo owner, else the status seat (recipient.resolve)."""
    rec = None
    try:
        con = _telemetry.connect(ro=True, timeout=2)
        try: r = con.execute("SELECT submitter FROM job_submitters WHERE brief_id=? AND submitter!='rv' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        finally: con.close()
        rec = r[0] if r else None
    except Exception as exc: logging.getLogger(__name__).debug("submitter lookup failed: %s", type(exc).__name__)
    owner = sr.brief_owner(tid, text)
    return recipient.resolve(rec, text, rec or owner)


def bounce_reason(errs):
    t = " ".join(errs).lower()
    collision = any("collides with" in str(e) for e in errs)
    if collision: return "review_id_collision"
    for e in errs:
        if (c := brief_reason.cause(e)): return c
    if "duplicate" in t or "already exists" in t: return "duplicate"
    if "first two lines" in t or "frontmatter" in t: return "bad_format"
    if any(x in t for x in ("no cwd: header", "cwd missing", "cwd is not a directory", " is not a directory", "is not an absolute path", "line 1 must be cwd", "first line must be cwd", "frontmatter brief has no cwd")): return "cwd_missing"
    if "id " in t: return "bad_id"
    if "large" in t or "size" in t or "bytes" in t: return "brief_too_large"
    if "output" in t: return "missing_output"
    if "check" in t or "test" in t: return "no_check"
    if "task" in t: return "empty_task"
    return "other"


def _automatic_sender(tid, text=""):
    """True when a brief was queued by a generator rather than a session (by: tool:owner, or a generated id with no by)."""
    by = _history.by_value(text or "")
    if by:
        return by.split(":", 1)[0].strip().lower() in _AUTO_BY
    return recipient.is_automated(tid)


def bounce(tid, errs, text="", root=None, post=None):
    """Never silently drop a rejected brief: one bus line to its submitter (key = brief id) and a copy in queue-rejected/.
    A duplicate id is labelled duplicate and logged apart, never counted as a bounce.
    A rejection for a private key or token never copies the brief text: queue-rejected/ stays free of it."""
    root = pathlib.Path(root or ROOT)
    reason = bounce_reason(errs)
    scrub_text = _telemetry.scrub   # same rule as the runner's note(): text quoted from a brief is scrubbed before it leaves this host
    if reason == "duplicate":
        summary = scrub_text(f"swarm brief {tid} duplicate: {'; '.join(errs)[:280]}")
        brief_note("duplicate", tid, summary, root=root)
        return summary
    summary = scrub_text(f"swarm brief {tid} bounced ({reason}): {'; '.join(errs)[:280]} -- fix: {views.BRIEF_FIX.get(reason, 'make the error above right and resubmit')}")
    if (root / "queue").is_dir():   # live queue only: post and keep the rejected brief, never lose it
        # a repeat bounce of the same base id for the same reason, or an automatic sender's review-id collision, goes to the audit mailbox
        auto_collision = reason == "review_id_collision" and _automatic_sender(tid, text)
        to = _config.site("audit") if (brief_reason.repeat_bounce(root, tid, reason) or auto_collision) else submitter_for(tid, text)
        # the session running `swarm add` reads the refusal on stderr, so no bus echo to it; BUS_SENDER is no session (systemd sets it)
        me = _history.current_session() or os.environ.get("CRSS_SESSION_NAME", "").strip()
        if not me or recipient.mailbox_of(me) != recipient.mailbox_of(to): (post or post_bus)(summary, f"brief-{tid}", to=to, sender="swarm-intake")
        brief_note("bounced", tid, summary, root=root)
        refused = "\n".join(str(e) for e in errs)
        secret = (bool(privacy.privacy_unsafe(text or "")) or bool(privacy.privacy_unsafe(refused))
                  or any(re.search(r"private literal (?:key|token)", e or "", re.I) for e in errs))   # a literal key/token never lands in queue-rejected/, in the brief text or in the refusal itself
        if not secret:
            try:
                d = root / "queue-rejected"; d.mkdir(exist_ok=True)
                (d / f"{tid}.md").write_text(text or "\n".join(errs) + "\n")
            except OSError: pass
    return summary


def splice_context(text, tid, root=None):
    """Move repeated multi-paragraph context out of a brief into work/<id>-context.md, referenced by path."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if len(p.strip()) >= 120]
    dup = sorted((p for p, n in collections.Counter(paras).items() if n > 1), key=len, reverse=True)[:10]
    if not dup: return text, ""
    p = pathlib.Path(root or ROOT) / "work" / f"{tid}-context.md"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n\n".join(dup) + "\n")
    except OSError:
        return text, ""
    short = f"(shared context is in {p}; read it first)"
    for block in dup: text = text.replace(block, short)
    return text, f"spliced {len(dup)} repeated block(s) into {p}"


def split_brief(text, tid, limit, root=None):
    """Numbered parts that each fit the lane limit plus a final merge job; [] when it cannot split."""
    root = pathlib.Path(root or ROOT)
    h, body = header(text)
    head = (f"cwd: {h.get('cwd', '')}\nlane: {_settings.effective_lane(h.get('lane', 'any'), load())}\n"
            + "".join(f"{k}: {h[k]}\n" for k in h if k not in ("cwd", "lane")))   # every option (where/run/collect/tier/priority) must reach each part
    budget = max(200, limit - len(head.encode()) - 120)
    parts, cur = [], []
    lines = []
    for line in body.splitlines():   # a single huge line is cut too, so every part fits
        while len(line.encode()) > budget:
            cut = line.encode()[:budget].decode("utf-8", "ignore")
            cut = cut[:cut.rfind(" ")] if " " in cut else cut
            lines.append(cut); line = line[len(cut):].lstrip()
        lines.append(line)
    for line in lines:
        if cur and len("\n".join(cur + [line]).encode()) > budget:
            parts.append("\n".join(cur)); cur = [line]
        else:
            cur.append(line)
    if cur: parts.append("\n".join(cur))
    if len(parts) < 2: return []
    ids = []
    for i, part in enumerate(parts, 1):
        pid = f"{tid}-p{i}"
        part_text = _derived.mark_derived(root, pid, head + f"Part {i} of {len(parts)} of {tid}: {part.strip()}\n", load())
        (root / "queue" / f"{pid}.md").write_text(part_text)
        ids.append(pid)
    mid = f"{tid}-merge"
    merge_text = _derived.mark_derived(root, mid, head + f"Final merge of {tid}: the work is in parts {', '.join(ids)} (branches lane/<part>-swarm). "
        "Merge their commits into one change on this branch, run the check once, and report.\n", load())
    (root / "queue" / f"{mid}.md").write_text(merge_text)
    return ids + [mid]


def brief_fix(text, tid, root=None, lanes=None):
    """Mechanical fixes before bouncing: splice repeated context, then route or split an oversized brief.
    Returns (text, notes); text is '' when it was written as numbered parts instead."""
    root = pathlib.Path(root or ROOT)
    lanes = lanes if lanes is not None else load()["lanes"]
    notes = []
    kind = _telemetry.brief_type(tid, text)
    h, _ = header(text)
    lane, cwd = h.get("lane", "any"), pathlib.Path((h.get("cwd") or "").strip())
    if not (cwd.is_absolute() and cwd.is_dir()) or (lane != "any" and lane not in lanes):
        return text, notes   # not a fixable brief: problems() reports it and add bounces it
    fixed = _brief.with_deliverable_line(text, kind)
    if fixed != text:
        notes.append("added default Deliverable line"); text = fixed
    ignored = _settings.get("brief.ignored_lane_pins") or []
    if lane in ignored: lane = "any"   # an ignored pin runs as any: its lane's brief limit and routing do not apply, and cmd_add queues it as any
    lim, size = brief_limit(lane, lanes), len(text.encode())
    if lim and size > lim and h.get("where") not in ("sandbox", "sandbox-or-local") and tools.of(lanes.get(lane) or {}).checkout:   # a box or a tool without the repo cannot read a work/ path
        text, sn = splice_context(text, tid, root)
        if sn: notes.append(sn)
        h, _ = header(text)
        size = len(text.encode())
    if lim and size > lim:
        pub = None
        def usable(n):   # a lane that will actually take a `lane: <n>` build brief: a worker, not reviews-only, and can read this repo
            nonlocal pub
            L = lanes.get(n, {})
            if (L.get("cap") or 0) <= 0 or not tools.of(L).builds: return False
            if L.get("privacy", "any") == "any": return True
            if privacy.has_private_header(text) or privacy.privacy_scan(text): return False
            if pub is None:
                try:
                    pub = runner().public(str(cwd))
                except Exception: pub = False
            return pub
        fits = sorted((n for n in lanes if n != lane and n not in ignored and (brief_limit(n, lanes) == 0 or brief_limit(n, lanes) >= size) and usable(n)),
                      key=lambda n: brief_limit(n, lanes) or size)
        if fits:
            text = re.sub(r"(?m)^lane:.*$", f"lane: {fits[0]}", text, count=1)
            notes.append(f"oversized {size}>{lim} for {lane}: routed to {fits[0]}")
        else:
            ids = split_brief(text, tid, lim, root)
            if ids:
                notes.append(f"oversized {size}>{lim}: split into {', '.join(ids)}")
                text = ""
    return text, notes


def _repo_key(cwd):
    if not cwd: return ""
    r = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return os.path.realpath(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else os.path.realpath(str(cwd))


def _files_named(text):
    h, body = header(text)
    files = set()
    if h.get("paths"):
        files.update(x for x in re.split(r"[,\s]+", h["paths"].strip()) if x)
    for tok in re.findall(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]+", body):
        tok = tok.strip(".,;:()[]{}\"'`")
        if tok.startswith("./"): tok = tok[2:]
        if tok and not tok.startswith("http") and ".." not in tok and len(tok) < 200: files.add(tok)
    return files


def covers(named, path):
    """True when a brief's named files or directories (`tools/`, or `tools` in paths:) include path."""
    return path in named or any(path.startswith(n.rstrip("/") + "/") for n in named)


def overlap_warnings(text, tid, root=None):
    """Warn when a brief shares a repo and names a write-set file another queued brief names."""
    write_files = runner().write_files   # the runner's own write-set parser
    root = pathlib.Path(root or ROOT)
    h, body = header(text)
    repo, mine = _repo_key(h.get("cwd", "")), write_files(h, body)
    out = []
    if not mine: return out
    for p in sorted((root / "queue").glob("*.md")):
        if p.stem == tid: continue
        try: t2 = p.read_text(); h2, b2 = header(t2)
        except OSError: continue
        if _repo_key(h2.get("cwd", "")) != repo: continue
        theirs = write_files(h2, b2)
        ov = {f for f in mine if covers(theirs, f)} | {f for f in theirs if covers(mine, f)}
        if ov: out.append(f"warning: overlaps queued brief {p.stem} on {', '.join(sorted(ov))}")
    return out


def pin_warning(h):
    """A pinned lane skips load balancing and can use up one plan; an ignored pin (brief.ignored_lane_pins) runs as any, so it warns about nothing."""
    lane = (h.get("lane") or "any").strip()
    if lane == "any" or lane in (_settings.get("brief.ignored_lane_pins") or []): return ""
    return f"warning: pinned to {lane}, so it skips balancing between plans; use lane: any unless this lane is the point"


def where_host_warning(tid, h, body):
    """Warn (never refuse) when where: host has no host_why and the claim will drop the pin: name it so the asker can keep it."""
    if (h.get("where") or "").strip() != "host" or h.get("host_why") or h.get("session"): return ""
    cwd = (h.get("cwd") or "").strip()
    if not cwd or not pathlib.Path(cwd).is_dir(): return ""
    try:
        need = getattr(runner(), "host_need", None)
        if not need or need(tid, cwd, body, _brief.options(h)): return ""
    except Exception: return ""
    return "warning: where: host will be ignored at claim (no host_why: and a box can run it); add host_why: WHY to keep it on this host"


def artifact_warning(text):
    """Warn (never refuse) when a brief links a Claude artifact: a swarm job has no Claude sign-in and cannot open it."""
    m = re.search(r"claude\.ai/(?:public/)?artifacts?|claudeusercontent\.com", text or "")
    if not m: return ""
    return f"warning: brief links {m.group(0)}: a swarm job has no Claude sign-in and cannot open it; save the page's text or a screenshot to a file and name that path"


def cwd_repo_warning(tid, h, text):
    """Warn (never refuse) when a build brief's cwd is not a git checkout and it names no output: file."""
    cwd = (h.get("cwd") or "").strip()
    if not cwd or h.get("output") or _telemetry.brief_type(tid, text) != "build" or _brief.is_checkout(cwd): return ""
    return (f"warning: build brief cwd {cwd} is not a git checkout, so its work has no branch to land on; "
            "point cwd: at the repo checkout (repo: NAME) or add output: PATH for the file it writes")


def queued_twin(h, body, tid):
    """Id of a queued or taken brief that asks for the same work (reviews.job_key), else None."""
    from swarm.core import reviews
    key = reviews.job_key(h, body)
    for d in ("queue", "taken"):
        for p in (ROOT / d).glob("*.md"):
            if p.stem == tid: continue
            try: h2, b2 = header(p.read_text(errors="replace"))
            except OSError: continue
            if reviews.job_key(h2, b2) == key: return p.stem
    return None


def drain_rate(hours=2, root=None, now=None):
    """Recent completed jobs per hour over the last hours (telemetry, else dated terminal status rows)."""
    root = pathlib.Path(root or ROOT)
    now = time.time() if now is None else now
    stamp = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    n = None
    p = db_path(root)
    if p.exists():
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
            try:
                n = con.execute("SELECT count(*) FROM jobs WHERE ended>=? AND ended<=?", (stamp(now - hours * 3600), stamp(now + 60))).fetchone()[0]
            finally: con.close()
        except Exception: n = None
    if not n:
        n = sum(1 for f in sr.status_rows(root, hours, at=now) if f[3] in ("ok", "reviewed", "noop", "no_work", "dropped") or f[3].startswith("fail"))
    return n / hours if n else None


ETA_MIN_JOBS = 5   # fewer finished jobs than this and an ETA is a guess


def held_why(tid=None):
    """'held: ...' when queued jobs wait on a drain, or this one cannot start (every lane that could take it already tried); else ''."""
    if tid and (hold := _history.disk_hold(ROOT, _config._block("tidy"))): return f"held: {hold}; no job starts until space is freed"
    from swarm.core import claim as _claim
    drain = _claim.draining(ROOT)   # a restart drain holds new host starts while running jobs finish; a manual drain stops every start
    if drain: return "held: drain on (swarm resume)"
    if not tid: return ""
    try:
        R = runner(); R.load_tried()
        p = ROOT / "queue" / f"{tid}.md"; text = p.read_text(errors="replace") if p.exists() else ""; want = re.search(r"(?m)^lane:[ \t]*(\S+)", text)
        lanes = {k for k, v in load()["lanes"].items() if not _claim.wrong_type(v, tid, text, pinned=bool(want) and want[1] == k)}
        if R.all_lanes_tried(tid, lanes): return "held: every lane already tried it"
    except Exception as exc: logging.getLogger(__name__).debug("status runner read failed: %s", type(exc).__name__)
    return ""


def queue_eta(tid):
    """Queue position among queued briefs in the runner's order (tier, priority higher first, then age) and ETA from the recent drain rate."""
    from swarm.core import claim as _claim
    qd = ROOT / "queue"
    if not qd.exists(): return ""
    files = [p for p in qd.glob("*.md")]
    try:
        prios, tiers = {}, {}
        dflt = int(_config.tuning(load(), "default_priority"))
        for p in files:
            text, headers, _body = _brief._read_brief_entry(p)
            prios[p] = _claim.priority_of(p, headers=headers, default=dflt)
            tiers[p] = _claim.tier_of(p, text=text)
        files.sort(key=lambda p: _claim.queue_order_key(p, tiers[p], prios[p]))
    except Exception:
        return ""
    ids = [p.stem for p in files]
    if tid not in ids: return ""
    pos = ids.index(tid) + 1
    if why := held_why(tid): return f"queue position {pos} of {len(ids)}, {why}"
    ahead = pos + len(ids)   # allow as many more jobs placed ahead as are queued now
    ahead_ids = [p.stem for p in files[:pos - 1]]
    named = ""
    if ahead_ids:
        me = files[pos - 1]
        labels = []
        for p in files[:pos - 1]:
            bits = []
            if tiers[p] < tiers[me]: bits.append("tier %d" % tiers[p])
            elif prios[p] > prios[me]: bits.append("priority %d" % prios[p])
            elif p.stem.startswith("rv") and not me.stem.startswith("rv"): bits.append("review")
            else: bits.append("older")
            labels.append(f"{p.stem} ({', '.join(bits)})")
        named = "; placed ahead: " + ", ".join(labels)
    rate = drain_rate()
    if rate and rate * 2 >= ETA_MIN_JOBS:   # drain_rate counts over 2 h
        lo, hi = pos / rate * 60, ahead / rate * 60
        return f"queue position {pos} of {len(ids)}, ETA ~{lo:.0f} min to ~{hi:.0f} min (allowing jobs placed ahead; {rate:.1f} jobs/h recent drain){named}"
    kind = "rv" if tid.startswith("rv") else "work"
    med = median_wait(kind)
    if med is None: return f"queue position {pos} of {len(ids)}, ETA unknown (too few finished jobs){named}"
    lo, hi = pos * med / 60, ahead * med / 60
    return f"queue position {pos} of {len(ids)}, ETA ~{lo:.0f} min to ~{hi:.0f} min (allowing jobs placed ahead; median wait {kind} {med / 60:.0f} min){named}"


def median_wait(kind, hours=168):
    """Median wait_s of finished jobs of this kind in the window, from telemetry."""
    p = db_path(ROOT)
    if not p.exists(): return None
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute("SELECT wait_s FROM jobs WHERE kind=? AND wait_s IS NOT NULL AND ended>=strftime('%Y-%m-%dT%H:%MZ','now','-"
                               + str(hours) + " hours') ORDER BY wait_s", (kind,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    v = sorted(r[0] for r in rows)
    return v[len(v) // 2] if len(v) >= ETA_MIN_JOBS else None


def dup_head(body):
    """The first 3 non-header lines of a brief body: blank lines and header lines (key: value with a known key) skipped."""
    out = []
    for line in body.splitlines():
        s = line.strip()
        if not s: continue
        if re.match(r"[A-Za-z0-9_-]+:", s) and s.split(":", 1)[0].strip() in KEYS: continue
        out.append(s)
        if len(out) == 3: break
    return "\n".join(out)


def dup_of(cwd, body, root=None, dirs=None):
    """Id of a brief already queued, taken or done (done/ only when younger than 24 h) with the same cwd and the same first 3 non-header lines, else None.
    dirs limits the directories scanned (fill.py sweeps: a repeat its fresh() allows must not be refused by done/)."""
    root = pathlib.Path(root or ROOT)
    head = dup_head(body)
    if not head: return None
    cutoff, rcache = time.time() - 86400, {}
    def real(p):
        if p not in rcache: rcache[p] = os.path.realpath(p)
        return rcache[p]
    target = real((cwd or "").strip())
    for d in (dirs or ("queue", "taken", "done")):
        files = list((root / d).glob("*.md"))
        if d == "done":
            keep = []
            for p in files:
                try:
                    if p.stat().st_mtime >= cutoff: keep.append(p)
                except OSError: continue
            files = keep
        for p in sorted(files):
            try: h2, b2 = header(p.read_text(errors="replace"))
            except OSError: continue
            if real((h2.get("cwd") or "").strip()) == target and dup_head(b2) == head:
                return p.stem
    return None


def pane_session():
    """The tmux pane's session name when $TMUX is unset (crss and a sanitized shell strip it): '' when no pane holds this process."""
    if os.environ.get("TMUX"):
        return ""
    try:
        r = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_pid} #{session_name}"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    if r.returncode != 0:
        return ""
    pids, p = set(), os.getpid()
    for _ in range(24):
        try:
            with open(f"/proc/{p}/stat") as fh:
                ppid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        if ppid <= 1: break
        pids.add(ppid)
        p = ppid
    for line in r.stdout.splitlines():
        pid, _, name = line.partition(" ")
        try:
            if int(pid) in pids and re.fullmatch(r"[\w.:-]+", name.strip()): return name.strip()
        except ValueError:
            continue
    return ""


def ask_usage_tokens(text):
    """Total tokens a provider run reports (usage json keys), else 0."""
    keys = dict(re.findall(r'"(input_tokens|output_tokens|total_tokens|completion_tokens|prompt_tokens|tokens)"\s*:\s*(\d+)', text or ""))
    if not keys: return 0
    if "total_tokens" in keys: return int(keys["total_tokens"])
    tot = int(keys.get("input_tokens", 0) or 0) + int(keys.get("output_tokens", 0) or 0)
    if tot: return tot
    return int(keys.get("completion_tokens", 0) or 0) + int(keys.get("prompt_tokens", 0) or 0) or int(keys.get("tokens", 0) or 0)


def ask_cost_usd(text, lane, tokens):
    """Cost the provider reported (the runner's parse_cost), else the lane's per-Mtok prices times the tokens."""
    c = None
    try: c = runner().parse_cost(text)
    except Exception as exc: logging.getLogger(__name__).debug("cost parse failed: %s", type(exc).__name__)
    if c is None:
        L = load()["lanes"].get(lane, {})
        try:
            pin, pout = float(L.get("price_in") or 0), float(L.get("price_out") or 0)
        except (TypeError, ValueError):
            pin = pout = 0.0
        c = (tokens * (pin + pout) / 2) / 1e6 if (pin or pout) and tokens else 0.0
    return float(c or 0.0)


def ask_lane_free(k, runmod, held, now):
    """True when lane k can start one prompt now: unheld, under cap, meter ok, host ok."""
    R = load()
    L = R["lanes"].get(k) or {}
    if k not in R["lanes"] or L.get("fallback"): return False
    gw = L.get("gateway")
    if held.get(gw, 0) > now and not runmod.live_ok(k): return False
    if runmod.paid_halted(k): return False
    try:
        q = probe.lane_quota(R, k, ROOT, now)
        if q.get("meter_used") is not None and float(q["meter_used"]) >= 0.98: return False
    except Exception as exc: logging.getLogger(__name__).debug("lane quota probe failed: %s", type(exc).__name__)
    try:
        rows = list(status_rows(6, True))
        taken = [p.stem for p in (ROOT / "taken").glob("*.md")]
        run = running(rows, taken)
    except Exception:
        run = {}
    if run.get(k, 0) >= runmod.eff_cap(k): return False
    if runmod.host_hold(k): return False
    if tools.of(L).plan_stop and not runmod.devin_ok(k) or runmod.plan_used(k) >= 98: return False
    if (ROOT / "DRAIN").exists(): return False
    return tools.of(L).asks


def ask_run_lane(lane, prompt, scratch):
    """Run one read-only prompt on a lane synchronously; (reply text, rc, err). Never touches a repo: scratch cwd."""
    runmod = runner()
    R = load()
    L = R["lanes"].get(lane) or {}
    if (L.get("privacy") or "any") != "any":   # a public-only lane gets the worktree guard (jobs carry it too)
        prompt = privacy.PUBLIC_ONLY_LINE + "\n\n" + prompt
    kind = tools.of(L)
    env, timeout = dict(os.environ), int(L.get("time_limit_s") or (3600 if kind.any_model else 900))
    if not kind.asks: return "", f"ask: lane {lane} tool {kind.name} has no read-only call", 127, None
    model, variant = L.get("model"), None
    if kind.any_model:
        with contextlib.suppress(Exception): model, variant = runmod.pool_model(L, {})
    if "key" in L:
        env.pop("OPENCODE_API_KEY", None); env.update(runmod.pool_env(L))
    ask_cmd = _settings.get("review.ask_cmd", R)
    if custom := ask_cmd.get(lane) or ask_cmd.get(str(L.get("model") or "").split("/")[-1]):
        pf = pathlib.Path(scratch) / "prompt.txt"; pf.write_text(prompt)
        cmd = [os.path.expanduser(x).replace("{file}", str(pf)) for x in custom]
    else: cmd = kind.ask(tools.Job(kind, L, prompt, cwd=scratch, model=model, variant=variant, limit=timeout, env=env, swarm=str(tool("swarm", ROOT))))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL, cwd=scratch)
        return r.stdout or "", r.stderr or "", r.returncode, None
    except subprocess.TimeoutExpired as e:
        err = (e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")) or str(e)
        return (e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")), err, 124, None
    except FileNotFoundError as e:
        return "", str(e), 127, f"ask: {e}"


def ask_queue_fallback(prompt):
    """No lane free: queue the text as a lane-any brief and return its job id."""
    base = pathlib.Path.home() / ".cache" / "swarm-ask"
    stamp = time.strftime("%Y%m%d%H%M%S")
    tid = f"ask-{stamp}"
    while any((ROOT / d / f"{tid}.md").exists() for d in ("queue", "taken", "done")) or (base / tid).exists():
        stamp = stamp + "x"
        tid = f"ask-{stamp}"
    home = base / tid
    home.mkdir(parents=True, exist_ok=True)
    asker = recipient.asker(env=os.environ)
    by = f"by: {asker}\n" if asker and re.fullmatch(r"[\w.:-]+", asker) else ""   # so done_push wakes whoever ran `swarm ask`
    text = f"cwd: {home}\nlane: any\n{by}\n{prompt.strip()}\n"
    text = privacy.redact(text, load())   # never queue a literal key/token from a mined prompt
    if privacy.privacy_scan(text):
        text = privacy.mark_private(text)
    tmp = ROOT / "queue" / f".{tid}.tmp"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(text)
    tmp.rename(ROOT / "queue" / f"{tid}.md")
    return tid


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


ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,80}")


def id_err(tid):
    return "" if ID_RE.fullmatch(tid or "") and "--" not in tid else f"bad id {tid!r} must match ^[a-z0-9][a-z0-9._-]{{2,80}}$ with no '--'"


def briefs_line(days=7):
    """One status line: bounced/auto-fixed/split briefs over the last days."""
    return _history.briefs_line(ROOT, days)


def ask_warning(tid, h, text):
    """campaign's missing-ask warning; silent when no table of asks (site.asks_file) is set, as there is no ask to name."""
    return _campaign.ask_warning(tid, h, text) if _settings.get("site.asks_file") else ""


def with_headers(text, flags):
    """The brief with these header lines set, cwd and lane first; a flag wins over a line that says something else."""
    h, body = _brief.parse_headers(text)
    h.update(flags)
    keys = [k for k in ("cwd", "lane") if k in h]
    return "".join(f"{k}: {h[k]}\n" for k in keys + [k for k in h if k not in keys]) + body


def unpushed(repo):
    """Commits of HEAD that no remote-tracking ref holds; 0 when git cannot say or the repo has no remote at all."""
    if not repo: return 0
    r = subprocess.run(["git", "-C", repo, "remote"], capture_output=True, text=True)
    if r.returncode != 0 or not r.stdout.strip(): return 0   # no remote at all: nothing to warn about
    r = subprocess.run(["git", "-C", repo, "rev-list", "--count", "HEAD", "--not", "--remotes"], capture_output=True, text=True)
    return int(r.stdout) if r.returncode == 0 and r.stdout.strip().isdigit() else 0


def host_only_line(tid, h, body):
    """The one-line host-only reason `swarm add` and `swarm show` both print; '' when a box can take the brief."""
    try:
        fn = getattr(runner(), "host_only_reason", None)
        if not fn: return ""
        reason = fn(tid, _brief.options(h), (h.get("cwd") or "").strip(), body)
        line = offload.host_why_line(reason)
        if reason and reason.get("kind") == "brief names a live file":
            line += "; if that file is not needed, add where: sandbox with run: CMD to run the brief on a box; if a box must read it, git add it (git add -f if git ignores it)"
        return line
    except Exception: return ""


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


def _asks_file():
    """The table of asks that campaign ids name: site.asks_file, else ASKS.md in site.ledger; a file that is not there reads as empty."""
    return _settings.path("site.asks_file") or pathlib.Path(_config.site("ledger") or ROOT / "ledger").expanduser() / _settings.get("site.asks_file_name")


def lane_rate(rows, lane):
    """(success, done) in the window using the shared success definition; restart kills (rc=-9/-15) and requeues are not the lane's fault."""
    status_success = _telemetry.status_success
    rs = [r for r in _history.once_per_run(rows)
          if r[1] == lane and r[2] != "-"
          and (r[3] in ("ok", "reviewed", "noop", "no_work") or r[3].startswith("fail"))
          and not re.search(r"rc=-(9|15)\b", r[3])]
    return sum(1 for r in rs if status_success(r)), len(rs)


def cmd_lint(a):
    f = pathlib.Path(a.file)
    if (e := id_err(f.stem)): sys.exit(e)
    try: text = f.read_text(); err = problems(text, f.stem)
    except (OSError, UnicodeDecodeError) as e: text, err = "", [str(e)]
    h, body = header(text)
    if (lim := brief_limit(h.get("lane", "any"))) and len(text.encode()) > lim:
        print(f"warning: {len(text.encode())} bytes over {h.get('lane')} brief_max {lim}; add will splice/route/split it")
    if err:
        sys.exit("lint-brief failed:\n  " + "\n  ".join(err))
    print(f"ok {f.name}")
    warnings = [cwd_repo_warning(f.stem, h, text), pin_warning(h), where_host_warning(f.stem, h, body), artifact_warning(text), _brief.deliverable_warning(text), _brief.host_data_warning(text),
                _brief.private_host_warning(text), ask_warning(f.stem, h, text), *overlap_warnings(text, f.stem)]
    for w in filter(None, warnings): print(w)


def cmd_add(a):
    flags = {k: v for k in ("lane", "where", "run", "model") if (v := getattr(a, k, None))}
    if a.file:
        try: text = pathlib.Path(a.file).read_text()
        except (OSError, UnicodeDecodeError) as e: sys.exit(f"add: cannot read {a.file}: {getattr(e, 'strerror', None) or e}")
        tid = a.id or pathlib.Path(a.file).stem
        if tid == "stdin": tid += time.strftime("-%m%d%H%M%S")
    else:
        if not (a.repo and a.task): sys.exit("add: need FILE, or --repo R and --task T")
        text = with_headers(f"cwd: {a.repo}\n" + a.task.strip() + "\n", {"lane": "any", **flags})
        tid = a.id or (re.sub(r"[^a-z0-9]+", "-", a.task.lower())[:30].strip("-") or "task") + time.strftime("-%m%d%H%M")
    errs = []
    if (e := id_err(tid)): errs.append(e)
    from swarm.core import claim as _claim
    norm_err = None
    try: text = _claim.normalize_text(text)
    except ValueError as e:
        norm_err = brief_reason.named(str(e)); errs.append(norm_err)
    if norm_err is None:
        if a.file and flags: text = with_headers(text, flags)   # after the rewrite: a header put above frontmatter or a BOM would hide the file's own
        text = brief_reason.repair_cwd(text, tid)
        text, lifted = brief_reason.lift_headers(text)
        if lifted: print(f"fixed: {', '.join(lifted)} stood below a line that is no header; moved up")
        if (pri := getattr(a, "priority", None)) is not None:
            try: pri = int(pri)
            except (TypeError, ValueError): errs.append(f"add: --priority must be an integer, got {pri!r}")
            else: text = sr.with_priority(text, pri)
        if val := (getattr(a, "by", None) or "").strip():
            if not re.fullmatch(r"[\w.:-]+", val): errs.append(f"add: --by {val!r} must match [A-Za-z0-9_.:-]+")
            else: text = sr.with_by(text, val)
        if val := (getattr(a, "notify", None) or "").strip():
            if not re.fullmatch(r"[\w.:-]+", val): errs.append(f"add: --notify {val!r} must match [A-Za-z0-9_.:-]+")
            else: text = sr.with_notify(text, val)
    if norm_err is None:
        h, body = header(text)
        if not h.get("by"):
            asker = recipient.asker(text) or sr.current_session() or pane_session()
            if asker and re.fullmatch(r"[\w.:-]+", asker): text = sr.with_by(text, asker); h, body = header(text)
        if not (h.get("campaign") or "").strip() and (cid := _campaign.auto_campaign(tid, h, text)):
            text = _history.with_campaign(text, cid); h, body = header(text); print(f"fixed: campaign: {cid}")
        text = _derived.mark_derived(ROOT, tid, text, load())
    hits, unsafe = privacy.privacy_scan(text), privacy.privacy_unsafe(text)
    stop = False
    if unsafe:
        src_hits = privacy.privacy_unsafe(pathlib.Path(a.file).read_text()) if a.file else []
        for ln, n in src_hits or unsafe: print(f"{a.file or tid}:{ln}: private {n} (value withheld)", file=sys.stderr)
        print("  fix: rewrite without the literal key/token; name the secret by path or env var", file=sys.stderr)
        errs.append("private literal key/token in the text; rewrite without it")
        stop = True
    if hits and not stop:
        text = privacy.mark_private(text)
        for ln, n in dict.fromkeys(hits): print(f"private {a.file or tid}:{ln} {n} (value withheld)")
        if removed := sorted(k for k, v in load().get("lanes", {}).items() if v.get("privacy") != "any"):
            print(f"private marking removes public-only lanes: {', '.join(removed)}")
    if stop or errs: notes = []
    else: text, notes = brief_fix(text, tid)
    for n in notes:
        print("fixed: " + n)
        brief_note("split" if not text and n.startswith("oversized") else "auto-fixed", tid, n)
    if not text:
        if errs: print(bounce(tid, errs, text), file=sys.stderr); sys.exit("add rejected:\n  " + "\n  ".join(errs))
        print(f"queued numbered parts for {tid}"); return
    text = brief_reason.repair_cwd(text, tid)
    if not sr.by_value(text) and (sess := sr.current_session()): text = sr.with_by(text, sess)
    h, body = header(text)
    if n := unpushed(h.get("cwd", "")): print(f"warning: HEAD of {h['cwd']} has {n} commit(s) not on any remote; the job builds on them, so check its diff base before review", file=sys.stderr)
    for ln, line, why in brief_reason.findings(text):
        print(f"{a.file or tid}:{ln}: {line if not brief_reason._privacy_hit(line) else f'<private line {ln}>'}", file=sys.stderr)
        if fix := brief_reason.fix(why): print(f"  fix: {fix}", file=sys.stderr)
    errs += problems(text, tid)
    errs = list(dict.fromkeys(errs))
    if (held := _queue.id_holder(ROOT, tid))[0]:
        errs.append(f"duplicate: id {tid} is already held in {held[0]} "
                    f"(cwd {held[1].get('cwd') or 'unknown'}, by {held[1].get('by') or 'unknown'}); use a new id")
    if why := _queue.review_id_collision(ROOT, tid, (h.get("cwd") or "").strip(), (h.get("repo") or "").strip()): errs.append(why)
    if tid.startswith(("rv-", "rv2-")):
        scope = tid.split("-")[0] if _config.review_rule()[0] else ""
        seen, shas = _history.review_verdict_shas(_history.status_file(ROOT), _reviews._cli_target(tid), scope)
        sha = _brief.review_sha(text)
        if seen and (not sha or any(_brief.same_commit(sha, x) for x in shas)):
            errs.append(f"review verdict already exists for {_reviews._cli_target(tid)}" + (f" at {shas[0]}" if shas else ""))
    cwd0 = (h.get("cwd") or "").strip()
    if cwd0 and pathlib.Path(cwd0).is_dir():
        for w in _landing_state.input_file_warnings(cwd0, text): print(w)
    if tid.startswith("rv") and not errs and _claim.rv_no_diff(h.get("cwd", ""), body):
        print(f"rv {tid}: no diff against its base in {h['cwd']}; nothing to review, not queued"); return
    if twin := queued_twin(h, body, tid): errs.append(f"same cwd, headers and task text as queued/taken brief {twin}; not queued")
    if dup := dup_of(h.get("cwd", ""), body, ROOT): print(f"warning: same cwd and opening lines as {dup}; queue only if this is a new task")
    warnings = (cwd_repo_warning(tid, h, text), pin_warning(h), where_host_warning(tid, h, body), artifact_warning(text), _brief.deliverable_warning(text),
                _brief.host_data_warning(text), _brief.private_host_warning(text), ask_warning(tid, h, text))
    for w in filter(None, warnings): print(w)
    if tid.startswith(("rv", "rv2")) and _reviews._RETRY_ROUND.search(tid):
        sibs = _reviews.running_review_siblings(tid, cwd0 or "", ROOT)
        if sibs:
            errs.append(f"review still running: {', '.join(sibs[:3])}; one review per change, never paired")
    if errs: print(bounce(tid, errs, text), file=sys.stderr); sys.exit("add rejected:\n  " + "\n  ".join(errs))
    if (unpinned := _settings.unpinned_text(text)) != text: print(f"fixed: lane {h.get('lane')} pin ignored (brief.ignored_lane_pins); queued as lane: any"); text = unpinned; h, body = header(text)
    if getattr(a, "replace", None):
        try: cmd_cancel(argparse.Namespace(id=a.replace, why=f"replaced by {tid}"))
        except SystemExit as e: print(f"warning: {a.replace} not stopped ({e}); queueing {tid} anyway")
    (ROOT / "queue").mkdir(parents=True, exist_ok=True)   # a new state folder has none yet
    tmp = ROOT / "queue" / f".{tid}.tmp"; tmp.write_text(text); tmp.rename(ROOT / "queue" / f"{tid}.md")
    extra = queue_eta(tid)
    print(f"queued {tid} (lane {h.get('lane', 'any')}, {len(text)} bytes)" + (f"; {extra}" if extra else ""))
    if line := host_only_line(tid, h, body): print(line)
    if wake := recipient.wake_line(text): print(wake)


def cmd_cancel(a):
    """Stop ID in any state (12-24): a queued brief drops, a running one is stopped."""
    tid = _id(a); why = re.sub(r"\s+", " ", a.why).strip()
    if id_err(tid) or not why: sys.exit("cancel: need a valid ID and --why TEXT")
    _queue.cancel(ROOT, tid, why, drop_queued=lambda i, w: cmd_drop(argparse.Namespace(id=i, why=w)), scope_name=lambda i: runner().scope_name(i))


def cmd_drop(a):
    tid = _id(a); why = re.sub(r"\bmoved-to:", "superseded-by:", re.sub(r"\s+", " ", a.why).strip())
    why = re.sub(r"^carried by\s+([\w./-]+)", r"carried-by:\1", why)
    if re.fullmatch(r"[\w.-]+", tid) is None or not why: sys.exit("drop: need a valid ID and --why TEXT")
    extra = [b.strip() for b in (getattr(a, "branch", None) or [])]
    if any(not b or re.search(r"\s", b) for b in extra): sys.exit("drop: --branch takes a branch name with no spaces")
    kind, tgt = _history.parse_why(why)
    if kind == "" or (kind == "operator" and not tgt and not re.search(r"operator\s*:", why) and why.strip() != "operator"):
        why = "operator: " + why   # plain words: recorded as operator: <reason>
    _d, _p, text = brief_lookup(tid, "queue", "done", "queue-parked", "taken")
    _queue.drop(ROOT, tid, why, header=header(text)[0] if text else {}, place_of=brief_place,
                db_path=lambda: _telemetry.db_path(ROOT), tidy_reap=lambda *a, **k: _ops().tidy_reap(*a, **k),
                repos=_archive.configured_repos(ROOT) if "landed:" in why else (), extra=extra,
                listed=unlanded.listed_branches(ROOT, tid) if not text else ())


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
                                notify=getattr(a, "notify", None), replace=getattr(a, "replace", None), priority=getattr(a, "priority", None))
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


def cmd_queue(a):
    """Queued-brief counts grouped by raw by header, extracted owner, repo and lane."""
    views.queue_counts(ROOT, _repo_key)


def cmd_unlanded(a):
    fresh = bool(getattr(a, "fresh", False))
    repo = getattr(a, "repo", None) or None
    state = ROOT / (f"unlanded_rows-{re.sub(r'[^A-Za-z0-9_.-]+', '_', os.path.basename(repo.rstrip('/')))}.json" if repo else unlanded.ROWS_FILE)
    if fresh or unlanded._cached_rows(state, time.time()) is None:
        try: _telemetry.ready()
        except SystemExit:
            if not fresh: raise
    unlanded.print_rows(ROOT, fresh=fresh, repo=repo)


def cmd_unlanded_rv(_):
    """Dry run of the reviewer-branch land rule: what the train would take, changed by nothing."""
    from swarm.core import config as _cfg
    from swarm.core.landing import ready as _ready
    cfg = (_cfg.load() or {}).get("landing") or {}
    repos = _ready.listed_repos(cfg, ROOT)
    rows = _ready.rv_land_candidates(ROOT, repos, None)
    print("\t".join(("branch", "repo", "ahead", "rv", "rv2")))
    for r in rows: print("\t".join(str(x) for x in (r[1], r[0], r[2], r[3], r[4])))
    print(f"count: {len(rows)} reviewer branches the rule would land")


def cmd_ls(a):
    out = views.job_list(ROOT)
    if any(e.get("state") == "queued" for e in out):
        from swarm.core import claim as _claim
        if _claim._run is None: runner()
        reasons = _claim.queue_reasons(ROOT, held_why())
        for e in out:
            if e.get("state") == "queued": e["reason"] = reasons.get(e["id"]) or ""
    if getattr(a, "json", False): print(json.dumps(out))
    else:
        print("\t".join(["id", "lane", "state", "wait", "run", "reason"]))
        for e in out: print("\t".join("-" if e.get(k) is None else str(e.get(k)) for k in ("id", "lane", "state", "wait", "run", "reason")))


def cmd_show(a):
    tid = _id(a)
    if not known_job(tid): sys.exit(f"no job {tid}")
    _d, bp, h = brief_header(tid)
    why = ""
    if brief_place(tid) in ("queue", "queue-parked") and bp:
        try:
            _hh, body = header(bp.read_text(errors="replace"))
            why = host_only_line(tid, _hh, body)
        except OSError: pass
    views.job_show(ROOT, tid, brief_place(tid), bp, h, lambda qp, root: held_why(tid) or runner().queued_block(qp, root), why)


def cmd_edit(a):
    tid = _id(a); p = ROOT / "queue" / f"{tid}.md"
    if not p.exists():
        place = brief_place(tid)
        sys.exit(f"edit: {tid} is {place or 'not queued'} (queued briefs only)")
    editor = os.environ.get("EDITOR") or "vi"
    with tempfile.TemporaryDirectory(prefix="swarm-edit-") as td:
        tmp = pathlib.Path(td) / p.name; shutil.copy2(p, tmp)
        try: r = subprocess.run([*shlex.split(editor), str(tmp)])   # EDITOR may carry arguments ("code --wait")
        except (OSError, ValueError, IndexError) as e: sys.exit(f"edit: cannot run EDITOR {editor!r}: {getattr(e, 'strerror', None) or e}")
        if r.returncode != 0: sys.exit(f"edit: editor exited {r.returncode}")
        try: text = tmp.read_text(errors="replace")
        except OSError: sys.exit("edit: editor left no brief copy; nothing changed")
        err = problems(text, tid)
        if err: sys.exit("edit: re-lint failed:\n  " + "\n  ".join(err))
        try:
            with p.open("r+") as f: f.write(text); f.truncate()   # r+ never creates: a brief taken while the editor was open must not be queued again
        except FileNotFoundError: sys.exit(f"edit: {tid} left the queue while the editor was open ({brief_place(tid) or 'gone'}); not changed")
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
    drops = _ops().drops_audit
    days = getattr(a, "days", 7)
    ops = _landing_state.json_read(ROOT / "ops_state.json", {})   # the hourly tick keeps its landed answers here: only new tips cost git calls
    rows = drops.classify_dropped(ROOT, days=days, cache=dict(ops.get("drops_landed") or {}) if isinstance(ops, dict) else None)
    actions = None
    if getattr(a, "requeue", False):
        old = drops.scan(ROOT, days)
        if pick := getattr(a, "id", None):
            old = [r for r in old if pick in (r.get("brief"), r.get("job"))]
        actions = drops.action_lines(drops.requeue_needs(old, ROOT, dry=getattr(a, "dry_run", False)))
    print(drops.render_dropped(rows, all_rows=getattr(a, "all", False), actions=actions), end="")


def cmd_wait(a):
    ids = list(getattr(a, "ids", []) or [])
    if not ids: sys.exit("wait: need ID...")
    for tid in ids:
        if not known_job(tid): sys.exit(f"wait: no job {tid}")
    if getattr(a, "on_done", False):
        return recipient.register_on_done(ROOT, ids, sr.current_session(), brief_place, recipient.resolve)
    if not needs.available(CRSS) and any(session_of(t) and brief_place(t) == "taken" for t in ids): sys.exit("wait: " + needs.session_missing(CRSS))
    recipient.wait_jobs(ROOT, ids, place_of=brief_place, session_of=session_of, crss=CRSS,
                      timeout=getattr(a, "timeout", None), as_json=getattr(a, "json", False))


def cmd_send(a):
    """swarm send ID TEXT: paste a follow-up into a `session: NAME` job; batch jobs get the add hint."""
    tid = _id(a); text = _txt(a)
    if not text: sys.exit("send: need ID then TEXT")
    name = session_of(tid)
    if not name:
        sys.exit(f"send: {tid} is a batch job; use `swarm add` to queue a follow-up brief (only session: NAME jobs take send)")
    if not CRSS: sys.exit("send: " + needs.session_missing(CRSS))
    try: raise SystemExit(recipient.run_notice([CRSS, "send", name, text], strict=True).returncode)
    except FileNotFoundError: sys.exit("send: " + needs.session_missing(CRSS))


def cmd_peek(a):
    tid, n = _id(a), getattr(a, "lines", None) or 30
    name = session_of(tid)
    if name and brief_place(tid) != "queue":
        if not CRSS: sys.exit("peek: " + needs.session_missing(CRSS))
        try: raise SystemExit(subprocess.run([CRSS, "peek", name, str(n)]).returncode)
        except FileNotFoundError: sys.exit("peek: " + needs.session_missing(CRSS))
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


def cmd_groom(a):
    """Groom the queue: drop dead/dedup, batch rb, merge fill kinds, park stale chains; --dry-run only prints rows."""
    print(_ops().groom({}, dry=a.dry_run))
    if a.dry_run:
        f = ROOT / "out" / "groom-dry.tsv"
        if f.exists():
            for row in f.read_text().splitlines()[1:]:
                c = row.split("\t", 2)
                if len(c) >= 2: print(f"{c[0]}\t{c[1]}\t{c[2] if len(c) > 2 else ''}")


def cmd_queue_unmerge(a):
    """Undo a groom batch/fill merge from queue-merged/INDEX.tsv; refuses once the batch is taken."""
    res = _landing_batch.unmerge(ROOT, a.id); print(res)
    if not res.startswith("unmerged "): sys.exit(1)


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
    hits, unsafe = privacy.privacy_scan(prompt), privacy.privacy_unsafe(prompt)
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
        runmod, lane, deadline = runner(), None, time.time() + wait_s
        while True:
            held = feed.holds(ROOT, time.time())
            lane = next((k for k in order if ask_lane_free(k, runmod, held, time.time())), None)
            if lane or time.time() >= deadline: break
            time.sleep(5)
        if not lane:
            tid = ask_queue_fallback(prompt)
            wakes = _settings.get("site.bus") or _settings.get("site.session_cli")
            wake_text = "do not poll, its completion wakes you (site.bus or site.session_cli)" if wakes else f"follow it with: swarm wait {tid}"
            print(f"queued {tid} (lane any, {len(prompt)} bytes); {wake_text}")
            return
        out, errout, rc, errmsg = ask_run_lane(lane, prompt, scratch)
        if errmsg: sys.exit(errmsg)
        answer = out.strip()
        if rc != 0 or not answer:
            tail = re.sub(r"\s+", " ", (errout or out or "")[-400:])
            sys.exit(f"ask {lane} rc={rc} {tail}" if tail else f"ask {lane} rc={rc} empty reply")
        tokens = ask_usage_tokens(out + errout); cost = ask_cost_usd(out + errout, lane, tokens)
        print("\n".join(answer.splitlines()[:max_lines])); print(f"lane={lane} tokens={tokens} cost={cost:.6f}")
    finally: shutil.rmtree(scratch, ignore_errors=True)


def cmd_search(a):
    media.search(a.query)


def cmd_research(a):
    """Persistent research track: ledger, solution-only relay/AFnF arm/referee briefs, scores and back-off."""
    try: text = _research.cli(a, root=ROOT)
    except (KeyError, ValueError, OSError) as e: _fail(f"research {a.action}: {e.args[0] if isinstance(e, KeyError) else e}")
    print(text, end="" if getattr(a, "out", None) or getattr(a, "out_dir", None) else "\n")


def cmd_campaign(a):
    """Campaign view: report, landing plan (--plan) or reconcile (--reconcile) for briefs with campaign: ID (or an ASKS row id)."""
    cid = a.id.strip()
    if not cid: sys.exit("campaign: need an ID")
    if getattr(a, "plan", False):
        tests = {}
        try:
            tests = (load().get("landing") or {}).get("tests") or {}
        except Exception as exc: logging.getLogger(__name__).debug("landing tests config read failed: %s", type(exc).__name__)
        _campaign.plan(cid, root=ROOT, asks=_asks_file(), tests=tests)
    elif getattr(a, "reconcile", False):
        _campaign.reconcile(cid, root=ROOT, asks=_asks_file())
    else:
        _campaign.report(cid, root=ROOT, asks=_asks_file())


def cmd_trace(a):
    """One ASKS row's jobs, reviews, commit tips, landing, token/cost totals and wait/run times from telemetry."""
    try: views.trace_view(_telemetry, a.id, root=ROOT, as_json=getattr(a, "json", False))
    except ValueError as e: _fail(str(e))


def cmd_feedback(a):
    """File swarm feedback into FEEDBACK.tsv, close KEY with evidence, repair a landed row's sha, or list open and dropped rows."""
    raw = a.text; args = list(raw) if isinstance(raw, (list, tuple)) else ([raw] if raw else [])
    if args and args[0] == "close":
        if len(args) != 2: sys.exit("feedback close: needed KEY")
        try: row = _feedback.fb_close_row(ROOT, args[1], sha=getattr(a, "sha", None), stale_reason=getattr(a, "stale_reason", None))
        except (KeyError, ValueError) as exc: sys.exit(f"feedback close: {exc}")
        print(f"fb-{row[0]} {row[4]}" + (f" merge {row[10]}" if row[4] == "landed" else f": {row[9]}")); return
    if args and args[0] == "repair":
        if len(args) != 1: sys.exit("feedback repair: takes no further arguments")
        apply = getattr(a, "apply", False)
        rows = _feedback.fb_repair_landed(ROOT, apply=apply)
        for key, action, detail in rows: print(f"fb-{key}\t{action}\t{detail}")
        print(f"repair {'applied' if apply else 'dry'}: repointed {sum(1 for r in rows if r[1] == 'repointed')}, "
              f"dropped {sum(1 for r in rows if r[1] == 'dropped')}"); return
    text = sys.stdin.read() if (args and args[0] == "-") else (" ".join(args) if args else "")
    words = text.lower().split()
    if words in (["list"], ["ls"]): args = []   # `swarm feedback list` lists rows; never files "list" as feedback text, however it is spelled (fb-38b62b)
    if words[:1] == ["show"] and len(words) == 2:
        row = next((r for r in _feedback.read_rows(ROOT) if r[0] == words[1].removeprefix("fb-")), None)
        print("\t".join(row) if row else f"feedback show: no row {words[1]}"); sys.exit(0 if row else 1)
    if not args:
        rows = _feedback.read_rows(ROOT)
        for r in rows:
            if r[4] not in _feedback.TERMINAL: print("\t".join(r[:6] + [r[7], r[8][:60]]))
        dropped = [r for r in rows if r[4] == "dropped"]
        for r in dropped: print("\t".join(r[:6] + [r[7], "reason: " + (r[9] or "-")]))
        landed = [r for r in rows if r[4] == "landed" and r[6] and (d := _feedback.age_days(r[6])) is not None and d <= 7]
        if getattr(a, "from_name", None):
            landed = [r for r in landed if getattr(a, "from_name", None) in r[2].split(", ")]
        for r in landed: print(f"fb-{r[0]}\t{r[2]}\t{r[10]}")
        print(f"open {len(_feedback.fb_open_rows(ROOT))}, dropped {len(dropped)}"); return
    if len(words) < 2: sys.exit("feedback: empty note" if not words else f"feedback: {text.strip()!r} is no command and too short for a note; nothing filed")
    key, folded = _feedback.fb_file(text, a.kind, a.from_name or _feedback.fb_from(), root=ROOT)
    print(f"fb-{key} filed" + (" folded n+1" if folded else ""))


def cmd_news(a=None):
    """Print the newest 10 SWARM_NEWS.md entries."""
    print(sr.news_display(ROOT) or "swarm news: no entries")

def brief_place(tid):
    for d in ("queue", "taken", "queue-parked"):
        if (ROOT / d / f"{tid}.md").exists(): return d
    return None

def known_job(tid):
    if brief_place(tid) or (ROOT / "done" / f"{tid}.md").exists(): return True
    return bool(sr.latest_for_ids(sr.status_file(ROOT), [tid]))

def session_of(tid):
    """The crss session name a brief runs under (`session: NAME`), else None."""
    try:
        if actual := (ROOT / "out" / f"{tid}.sessionname").read_text().strip(): return actual
    except OSError: pass
    p = next((ROOT / d / f"{tid}.md" for d in ("taken", "queue", "done", "queue-parked") if (ROOT / d / f"{tid}.md").exists()), None)
    try: return p and header(p.read_text(errors="replace"))[0].get("session") or None
    except OSError: return None
