"""The swarm command: `swarm status` is the hourly read; `swarm add` validates and queues a brief. Settings live in the routing config."""
import argparse, collections, contextlib, difflib, importlib, io, json, os, pathlib, re, shlex, shutil, subprocess, sys, tempfile, time, types

from swarm.adapters import probe
from swarm.adapters.probe import offpeak_backlog, quota_pulse_lines  # noqa: F401  (queue.py reads offpeak_backlog through env.sw)
from swarm.addons import lazy
_bench, feed, _feedback, media = lazy("bench"), lazy("feed"), lazy("feedback"), lazy("media")
_operator, pulse, reports, _research = lazy("operator"), lazy("pulse"), lazy("reports"), lazy("research")
scorecard, tokens, _top, _ui = lazy("scorecard"), lazy("tokens"), lazy("top"), lazy("ui")
unlanded, views = lazy("unlanded"), lazy("views")
from swarm.app import FILL, OPS, routing, runner
from swarm.boxes import agent37, hamster, offload, mirror
from swarm.core import (allocator as _allocator, brief as _brief, campaign as _campaign, config as _config, derived as _derived, history as _history,
                        mirror as _mirror, notify as recipient, privacy, queue as _queue, release as _release, reviews as _reviews,
                        settings as _settings, state as _ops_state, telemetry as _telemetry, tools, quota as _quota)
from swarm.core.config import load
from swarm.core.history import counts as status_counts, report_outcome as outcome, restart_ages, resumed_attempts, running
from swarm.core.landing import archive as _archive, batch as _landing_batch, branch as _branch, proof as lp, ready as _ready, state as _landing_state, train as _train
from swarm.core.landing.state import ready_path, ready_rows
from swarm.core import needs
from swarm.core.paths import CODE, ROOT, only_installed, tool
from swarm.core.quota import go_meter, go_summary
from swarm.core.requeue import repo_candidates
from swarm.commands import ACTS, NEEDS, READS, READS_TELEMETRY, bind as _bind_commands, context as _context, options as _options

ROUTING = _config.PATH
brief_reason, sr = _brief, _history

def _ops():
    """The maintenance module, loaded on first use: it imports this one."""
    return importlib.import_module(OPS)

def _late(name): return lambda *a, **k: getattr(_ops(), name)(*a, **k)

_wired = _context.wire(globals())
CRSS, nudge = _wired.CRSS, _wired.nudge
_tested_owner_pr, _nudge_held, _nudge_send, _nudge_ctx = _wired.tested_owner_pr, _wired.nudge_held, _wired.nudge_send, _wired.nudge_ctx

KEYS = _options.KEYS
MAX_BRIEF = _options.MAX_BRIEF
TEMPLATE = _options.TEMPLATE
OPTIONAL = _options.OPTIONAL
_arg = _options.arg
FLAG, INT = _options.FLAG, _options.INT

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
    except Exception: pass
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

_AUTO_BY = frozenset(("groom", "groom-unreviewed", "merge_train", "merge-train", "swarm", "swarm-intake", "swarm-ops", "systemd"))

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
    drain = _claim.draining(ROOT)   # a waiting restart writes no DRAIN: starts keep going until it fires; only a manual drain holds
    if drain: return "held: drain on (swarm resume)"
    if not tid: return ""
    try:
        R = runner(); R.load_tried()
        p = ROOT / "queue" / f"{tid}.md"; text = p.read_text(errors="replace") if p.exists() else ""; want = re.search(r"(?m)^lane:[ \t]*(\S+)", text)
        lanes = {k for k, v in load()["lanes"].items() if not _claim.wrong_type(v, tid, text, pinned=bool(want) and want[1] == k)}
        if R.all_lanes_tried(tid, lanes): return "held: every lane already tried it"
    except Exception: pass   # a status line must print even when the runner cannot be read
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
    """One graceful restart, coalesced. Plain call returns at once: a detached waiter prints/writes the pending flag, waits quietly for running jobs (drain_limit, default 10 min) and restarts with WIP saved; --now keeps the old synchronous kill-and-requeue restart."""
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
    if getattr(a, "now", False):
        drained = True   # --now keeps the current behaviour: restart at once, jobs are saved and requeued
    else:
        (ROOT / ".restart_since").write_text(f"{time.time()}\n")   # the quiet wait starts now: no DRAIN, starts keep going, jobs started after it are not waited for
        drained = drain_wait()
        if overtaken():
            if pend.exists() and pend_parse(pend)[0] != "now": pend.unlink(missing_ok=True)
            (ROOT / ".restart_since").unlink(missing_ok=True)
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
    except Exception: pass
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
    except Exception:
        pass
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

ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,80}")
def id_err(tid):
    return "" if ID_RE.fullmatch(tid or "") and "--" not in tid else f"bad id {tid!r} must match ^[a-z0-9][a-z0-9._-]{{2,80}}$ with no '--'"

def briefs_line(days=7):
    """One status line: bounced/auto-fixed/split briefs over the last days."""
    return _history.briefs_line(ROOT, days)

def __getattr__(name):
    if name == "BRIEF_FIX": return views.BRIEF_FIX
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

def hamster_feed(root=None):
    return _feedback.hamster_feed() if root is None else _feedback.hamster_feed(root)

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

def _land_one(root, repo, br, base):
    """Land one branch through the merge train (the one lander), else say in one line why not."""
    repo = str(repo)
    res, waited = "", 0
    limit = float(_settings.get("landing.wait_s") or 600)
    while True:
        with contextlib.redirect_stdout(io.StringIO()):   # the pass's phase lines are diagnostics, not the verdict
            res = _train.run_tick(root=root, only_repo=repo, only_branch=br)
        if "another pass is running" not in res: break
        waited += 1
        time.sleep(5)
        if waited * 5 >= limit: return "merge train still busy; rerun the land command"
    name = pathlib.Path(repo).name
    mine = [p.split(" [briefs")[0] for p in res.split("; ") if p.startswith(f"{name} {br}: ")]
    anc = _branch._g(repo, "merge-base", "--is-ancestor", br, base)[0] == 0
    if anc and mine and ": merged" in mine[0]: return mine[0]
    if anc: return f"{br} already in {base}"
    if mine: return mine[0]
    if "another pass is running" in res: return "merge train busy; rerun the land command"
    if br in _ready.dropped_branches(root): return f"{br} dropped, not landed"
    for c in ready_rows(root):
        if len(c) > 5 and br in (c[0], c[1]):
            return f"{br}: {c[6] or c[5] or 'not ready to land'}"
    return f"{br}: no LAND_READY row (nothing reviewed to land)"


def cmd_land(a):
    as_json = bool(getattr(a, "json", False))
    tid = getattr(a, "id", None)
    if tid:
        lr = _ready; tid = tid.removesuffix(".md"); w = ROOT / "work" / tid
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
        fork = lr.git(str(w), "merge-base", base, br) or base   # the branch's own changes start at its fork point
        diff = lr.git(str(w), "diff", "--stat", f"{fork}..{br}") or "(no changes)"
        if not as_json: print(f"{tid}: {br} vs {base}\n" + diff)
        if getattr(a, "dry", False):
            if as_json: print(json.dumps({"id": tid, "branch": br, "base": base, "state": "dry", "diff": diff}))
            return
        land_line = _land_one(ROOT, repo, br, base) if repo else f"{br}: no repo worktree to land"
        if land_line and not as_json: print(land_line)
    _ready.save_table(ROOT)
    out = ready_path(ROOT).read_text(errors="replace")
    rows = [l for l in out.splitlines() if "\t" in l]
    nready = sum(1 for l in rows if l.endswith("READY") or "\tREADY\t" in l)
    if as_json: print(json.dumps({"state": "ok", "ready": nready, "rows": len(rows), **({"id": tid} if tid else {}), **({"land": land_line} if tid and land_line else {})}))
    else: print(f"LAND_READY: {nready} READY of {len(rows)} branches")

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
    for lane in lanes:
        v = L[lane]
        t = time.time()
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
            except subprocess.TimeoutExpired: out, rc = "timeout 120 s", 124
            except OSError: out, rc = f"cannot run {cmd[0]}; install it or set lanes.{lane}.bin", 127
        except Exception as e:
            out, rc, answered = str(e) if isinstance(e, LookupError) else f"{type(e).__name__}: {e}", 2, None
        ok = rc == 0 and bool(answered); bad = bad or not ok
        results.append({"lane": lane, "ok": ok, "rc": rc, "seconds": round(time.time() - t), "output": re.sub(r"\s+", " ", out[-300:]) if not ok else out})
        if not as_json: print(f"{lane:9} {'ok' if ok else 'FAIL rc=' + str(rc)} {time.time() - t:.0f}s" + ("" if ok else "  " + re.sub(r"\s+", " ", out[-300:])))
        time.sleep(3)
    if as_json: print(json.dumps({"lanes": results, "ok": not bad}))
    if bad: raise SystemExit(1)

def lane_rate(rows, lane):
    """(success, done) in the window using the shared success definition; restart kills (rc=-9/-15) and requeues are not the lane's fault."""
    status_success = _telemetry.status_success
    rs = [r for r in _history.once_per_run(rows)
          if r[1] == lane and r[2] != "-"
          and (r[3] in ("ok", "reviewed", "noop", "no_work") or r[3].startswith("fail"))
          and not re.search(r"rc=-(9|15)\b", r[3])]
    return sum(1 for r in rs if status_success(r)), len(rs)

def cmd_search(a):
    media.search(a.query)

def cmd_costbench(_): _operator.costbench(ROOT, tokens.run_summary)
def cmd_flyrouter_guard(_): sys.exit(probe.flyrouter_guard())

def cmd_fw_meter(a):
    sys.exit(probe.fw_meter(["--root", a.root] if a.root else []))

def cmd_a37_watch(a):
    offload.a37_watch()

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

def cmd_groom(a):
    """Groom the queue: drop dead/dedup, batch rb, merge fill kinds, park stale chains; --dry-run only prints rows."""
    print(_ops().groom({}, dry=a.dry_run))
    if a.dry_run:
        f = ROOT / "out" / "groom-dry.tsv"
        if f.exists():
            for row in f.read_text().splitlines()[1:]:
                c = row.split("\t", 2)
                if len(c) >= 2: print(f"{c[0]}\t{c[1]}\t{c[2] if len(c) > 2 else ''}")

def _swarm(*args):
    """Another `swarm` command as its own process, so it keeps its guards and locks."""
    return [sys.executable, str(tool("swarm", ROOT)), *args]

def cmd_train(a):
    """The landing pass (timer duty)."""
    raise SystemExit(subprocess.run(_swarm("ops", "--train", *(["--dry"] if a.dry else []))).returncode)

def cmd_tune(a):
    """The lane cap pass (timer duty)."""
    raise SystemExit(subprocess.run(_swarm("ops", "--tune", *(["--dry"] if a.dry else []))).returncode)

def cmd_hamster_feed(a):
    """Queue review briefs for the hamster lane (timer duty)."""
    hamster_feed(ROOT)

def cmd_queue_unmerge(a):
    """Undo a groom batch/fill merge from queue-merged/INDEX.tsv; refuses once the batch is taken."""
    res = _landing_batch.unmerge(ROOT, a.id); print(res)
    if not res.startswith("unmerged "): sys.exit(1)

def cmd_deploy(a):
    if not getattr(a, "back", False) and not needs.systemd_user_ok(): _fail("deploy: " + needs.SYSTEMD_FIX, 1)
    _release.main(a, config_path=_config.PATH)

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
                    "--summary", f"swarm: STUCK list now {stuck} (was {st['stuck']}); see STUCK.md"]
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

OPTIONAL = re.compile(r"(?:" + "|".join(sorted(_config.OPTIONAL_KEYS)) + r"):")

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

def cmd_landed_verify(a):
    """Audit the landed ledger against landed_proof; dry by default, --apply removes and requeues false rows."""
    root = pathlib.Path(a.root).expanduser().resolve() if getattr(a, "root", None) else ROOT
    print(_archive.render(_archive.scan(root, _telemetry.db_path(root), apply=a.apply)), end="")

def _asks_file():
    """The table of asks that campaign ids name: site.asks_file, else ASKS.md in site.ledger; a file that is not there reads as empty."""
    return _settings.path("site.asks_file") or pathlib.Path(_config.site("ledger") or ROOT / "ledger").expanduser() / _settings.get("site.asks_file_name")

def cmd_trace(a):
    """One ASKS row's jobs, reviews, commit tips, landing, token/cost totals and wait/run times from telemetry."""
    try: views.trace_view(_telemetry, a.id, root=ROOT, as_json=getattr(a, "json", False))
    except ValueError as e: _fail(str(e))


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
        _campaign.plan(cid, root=ROOT, asks=_asks_file(), tests=tests)
    elif getattr(a, "reconcile", False):
        _campaign.reconcile(cid, root=ROOT, asks=_asks_file())
    else:
        _campaign.report(cid, root=ROOT, asks=_asks_file())

def cmd_research(a):
    """Persistent research track: ledger, solution-only relay/AFnF arm/referee briefs, scores and back-off."""
    try: text = _research.cli(a, root=ROOT)
    except (KeyError, ValueError, OSError) as e: _fail(f"research {a.action}: {e.args[0] if isinstance(e, KeyError) else e}")
    print(text, end="" if getattr(a, "out", None) or getattr(a, "out_dir", None) else "\n")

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

def acts(a):
    """True when this command line changes something a copy of the code must leave alone: anything outside its own state
    directory, and everything but a read when that directory (SWARM_ROOT) belongs to an installed swarm."""
    if (ROOT / "current").exists() and a.cmd not in READS and not getattr(a, "dry_run", False) and not getattr(a, "dry", False): return True
    return {"caps": lambda: bool(a.pairs), "wait": lambda: a.on_done, "ops": lambda: not a.dry, "deploy": lambda: (CODE / ".git").is_file(),
            "landed-verify": lambda: a.apply, "doctor": lambda: bool(a.lanes), "drops": lambda: a.requeue and not a.dry_run,
            "init": lambda: False}.get(a.cmd, lambda: a.cmd in ACTS and not getattr(a, "dry_run", False))()


def _unmet(cmd):
    """What to configure before cmd can run, or ""."""
    if cmd not in NEEDS: return ""
    key, value = NEEDS[cmd]
    try: conf = load()
    except SystemExit: conf = {}
    if key == "sandbox":
        have = (conf.get("sandbox") or {}).get("provider") or []
        return "" if value in ([have] if isinstance(have, str) else have) else f'"{value}" in sandbox.provider'
    return "" if any(v.get(key) == value for v in (conf.get("lanes") or {}).values()) else f'a lane with "{key}": "{value}"'

def _command_names():
    return {n for row in COMMANDS for n in row[0].split()} | {"hamster", "help"}

def _own_command(word, args):
    """Run a command of site.passthrough in place of this process; a word nobody knows ends in one line."""
    if cmd := _settings.get("site.passthrough").get(word):
        cmd = [os.path.expanduser(x) for x in ([cmd] if isinstance(cmd, str) else cmd)]
        try: os.execvp(cmd[0], [*cmd, *args])
        except OSError as e: sys.exit(f"swarm {word}: cannot run {cmd[0]} ({e.strerror}); see site.passthrough")
    if need := _unmet(word):
        only_installed(f"swarm {word}")
        sys.exit(f"swarm {word}: needs {need} in {_config.active_path()}")
    names = _command_names()
    if word and not word.startswith("-") and word not in names:
        matches = difflib.get_close_matches(word, names, n=1)
        hint = f" did you mean 'swarm {matches[0]}'?" if matches else ""
        sys.exit(f"swarm: no command {word!r};{hint} swarm --help lists them, site.passthrough in {_config.active_path()} adds your own")

def main():
    started, failed = time.monotonic(), False
    try:
        try:
            _own_command(*(sys.argv[1:2] or [""]), sys.argv[2:])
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
        except SystemExit as e:
            failed = e.code not in (0, None); raise
        except BaseException:
            failed = True; raise
    finally:
        verb = (sys.argv[1:2] or [""])[0]   # a mistyped word may be a path or a name: keep known commands only
        help_only = any(w in ("-h", "--help") for w in sys.argv[1:]) or sys.argv[1:2] == ["help"]
        if not help_only:
            _telemetry.record_usage("command", verb if verb in _command_names() else "other", time.monotonic() - started, failed)

def cmd_run(_=None):
    """The queue runner, what the service unit starts."""
    runner().main()

def cmd_ops(a):
    """One maintenance pass (core duties, or only landing or lane caps); its module reads --dry from the command line."""
    _ops().cli([f"--{k}" for k in ("train", "tune", "dry") if getattr(a, k)])()

def cmd_fill(a):
    """Queue standing repo work."""
    importlib.import_module(FILL).main(a.round, a.kinds)

def cmd_land_ready(a=None):
    if getattr(a, "triage", False):
        from swarm.addons import land_share as _ls
        print("\t".join(_ls.TRIAGE_HEADER))
        for r in _ls.triage_ready(ROOT): print("\t".join(str(r[k]) for k in _ls.TRIAGE_HEADER))
        return
    for r in _ready.rows(_ready.listed_repos(load().get("landing", {}), ROOT)): print("\t".join(r[:7]))

def cmd_sync_public(_):
    raise SystemExit(importlib.import_module("swarm.addons.sync_public").main())

COMMANDS = _bind_commands(globals())

def _main():
    p = argparse.ArgumentParser(prog="swarm", description=__doc__)
    s = p.add_subparsers(dest="cmd", required=True)
    for row in COMMANDS:
        names, help, fn, args, *opts = row
        if _unmet(names): continue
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
    argv = sys.argv[1:]
    if argv[:1] == ["help"]: argv = argv[1:] + ["--help"] if len(argv) > 1 else ["--help"]
    a = p.parse_args(argv or None)
    if sys.argv[1:2] == ["help"]: p.error("expected help [COMMAND [SUBCOMMAND]]")
    if acts(a): only_installed(f"swarm {a.cmd}")
    need_ready = a.cmd in READS_TELEMETRY
    if need_ready and a.cmd in ("pulse", "now") and not (getattr(a, "fresh", False) or getattr(a, "lane", None) or getattr(a, "json", False) or getattr(a, "hours", 24) not in (None, 24)):
        try: (ROOT / "PULSE_SNAPSHOT.md").read_text(); need_ready = False
        except (OSError, UnicodeDecodeError): pass
    if need_ready: _telemetry.ready()
    a.f(a)


if __name__ == "__main__":
    main()
