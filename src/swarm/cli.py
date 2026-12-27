"""The swarm command: `swarm status` is the hourly read; `swarm add` validates and queues a brief. Settings live in the routing config."""
import argparse, collections, contextlib, importlib, io, json, os, pathlib, re, shlex, shutil, subprocess, sys, tempfile, time, types

from swarm.adapters import probe
from swarm.adapters.probe import offpeak_backlog, quota_pulse_lines  # noqa: F401  (queue.py reads offpeak_backlog through env.sw)
from swarm.addons import bench as _bench, feed, feedback as _feedback, media, operator as _operator, pulse, reports, research as _research, scorecard, tokens, unlanded, views
from swarm.addons.feedback import hamster_feed
from swarm.app import FILL, OPS, routing, runner
from swarm.boxes import agent37, hamster, offload, mirror
from swarm.core import (allocator as _allocator, brief as _brief, campaign as _campaign, config as _config, derived as _derived, history as _history,
                        mirror as _mirror, notify as recipient, privacy, queue as _queue, release as _release, reviews as _reviews, settings as _settings, telemetry as _telemetry, tools, quota as _quota)
from swarm.core.config import load
from swarm.core.history import counts as status_counts, report_outcome as outcome, restart_ages, resumed_attempts, running
from swarm.core.landing import archive as _archive, batch as _landing_batch, branch as _branch, proof as lp, ready as _ready, state as _landing_state, train as _train
from swarm.core.landing.state import ready_path, ready_rows
from swarm.core import needs
from swarm.core.paths import CODE, ROOT, only_installed, tool
from swarm.core.quota import go_meter, go_summary
from swarm.core.requeue import repo_candidates

ROUTING = _config.PATH
brief_reason, sr = _brief, _history
_brief.PRIVACY_HIT = lambda text: bool(privacy.privacy_scan(text or ""))
_brief.PRIVACY_SCAN = lambda text: privacy.privacy_scan(text or "")
_brief.CONF_LOADER = lambda: _config.load()
_brief.REPO_CANDIDATES = repo_candidates

def _ops():
    """The maintenance module, loaded on first use: it imports this one."""
    return importlib.import_module(OPS)

def _late(name): return lambda *a, **k: getattr(_ops(), name)(*a, **k)

reports.PULSE.update(ROOT=ROOT, ready_tsv=_landing_state.ready_path("").name, train_json=_landing_state.train_path("").name, routing=routing,
                     routing_source=_config.ROUTING_NAME, sandbox_a37=agent37, telemetry=_telemetry, archive_land=_archive, notify_once=_late("notify_once"))

_history.HOOKS.update(routing_load=lambda *a, **k: _config.load(*a, **k), ready_rows=ready_rows, train_line=lambda root, ready: _branch.status_line(root, ready),
                      git_text=recipient.git_text, notify_load=recipient.notify_load)

_campaign._CAMPAIGN_HOOKS.update(lp=lp, routing=routing, sr=sr, brief=_brief, history=_history, land_ready=_ready, merge_train=_train, ROOT=ROOT)
_campaign.ROOT, _campaign.KNOWN = ROOT, _config.HEADER_KEYS

def _tested_owner_pr(root):
    try:
        st = recipient.notify_load(_landing_state.train_path(root), {})
        if not isinstance(st, dict) or "auto_repos" not in st: return {}
        dropped = _branch._dropped(root)
    except (OSError, ValueError):
        return {}
    out = {}
    for branch, v in st.get("branches", {}).items():
        repo = v.get("repo")
        if v.get("state") != "tested" or branch in dropped or not repo or os.path.realpath(repo) in st["auto_repos"]: continue
        vs = _branch._tested_verdicts(root, branch, v)
        if "land" not in vs and ("drop" in vs or not any(_branch._review_none(root, t) for t in _branch._tested_tids(branch, v))): continue
        train = v.get("train") or f"lane/{_branch._tested_tids(branch, v)[0]}-train"
        sha = recipient.branch_sha(branch, {}, {"r": [repo]}, "r") or v.get("src") or ""
        out[branch] = ([os.path.basename(repo), branch, "", "land", "owner PR from " + train, "READY"], sha)
    return out

def _nudge_held():
    try: return {os.path.basename(x.rstrip("/")) for x in (_config.load().get("landing") or {}).get("hold", [])}
    except BaseException: return set()

def _nudge_send(s, m):
    return recipient.crss_send(nudge.CRSS, recipient.run_notice, s, m, timeout=120)

def _nudge_ctx():
    r = nudge.ROOT
    return recipient.NudgeCtx(
        root=r, crss=nudge.CRSS, now=nudge.NOW,
        rows_fn=lambda: ready_rows(r),
        status_rows_fn=lambda: _history.rows(sr.status_file(r)),
        row_stamp=sr.row_stamp, brief_owner=sr.brief_owner,
        resolve_recipient=recipient.run_notice,
        send_fn=_nudge_send,
        held_fn=_nudge_held, tested_prs_fn=lambda: _tested_owner_pr(r),
        is_automated=recipient.is_automated, seen_file=recipient.seen_file,
        base_of=recipient._base, pending_bases=recipient.pending_bases)

CRSS = _settings.session_cli()
nudge = types.SimpleNamespace(
    ROOT=ROOT, CRSS=CRSS, NOW=time.time, _LIVE=[None], OWNER=recipient.OWNER,
    parked_names=lambda: recipient.parked_names(nudge._LIVE[0]),
    wake_failures=lambda live, parked, now: recipient.wake_failures(live, parked, now, _nudge_ctx()),
    main=lambda: recipient.nudge_main(_nudge_ctx()),
)

recipient.ROOT = ROOT
recipient.CRSS = CRSS
recipient.HOOKS.update(land_ready=_ready, campaign=_campaign, nudge=nudge, history=_history, landed_info=_late("_landed_info"),
                       note=lambda *cells: runner().note(*cells), db_path=lambda root: db_path(root))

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
    at = tid.startswith("rv") and h.get("commit") and pathlib.Path(h.get("repo", "")).is_dir()   # an rv brief outlives its worktree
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
    for e in errs:
        if (c := brief_reason.cause(e)): return c
    t = " ".join(errs).lower()
    if "duplicate" in t or "already exists" in t: return "duplicate"
    for e in errs:
        if (c := brief_reason.cause(e)): return c
    if "first two lines" in t or "frontmatter" in t: return "bad_format"
    if "cwd" in t: return "cwd_missing"
    if "id " in t: return "bad_id"
    if "large" in t or "size" in t or "bytes" in t: return "brief_too_large"
    if "output" in t: return "missing_output"
    if "check" in t or "test" in t: return "no_check"
    if "task" in t: return "empty_task"
    return "bad_format"

def bounce(tid, errs, text="", root=None, post=None):
    """Never silently drop a rejected brief: one bus line to its submitter (key = brief id) and a copy in queue-rejected/.
    A duplicate id is labelled duplicate and logged apart, never counted as a bounce."""
    root = pathlib.Path(root or ROOT)
    reason = bounce_reason(errs)
    scrub_text = _telemetry.scrub   # same rule as the runner's note(): text quoted from a brief is scrubbed before it leaves this host
    if reason == "duplicate":
        summary = scrub_text(f"swarm brief {tid} duplicate: {'; '.join(errs)[:280]}")
        brief_note("duplicate", tid, summary, root=root)
        return summary
    summary = scrub_text(f"swarm brief {tid} bounced ({reason}): {'; '.join(errs)[:280]} -- fix: {BRIEF_FIX[reason]}")
    if (root / "queue").is_dir():   # live queue only: post and keep the rejected brief, never lose it
        to = submitter_for(tid, text)   # the session running `swarm add` reads the refusal on stderr, so no bus echo to it; BUS_SENDER is no session (systemd sets it)
        me = _history.current_session() or os.environ.get("CRSS_SESSION_NAME", "").strip()
        if not me or recipient.mailbox_of(me) != recipient.mailbox_of(to): (post or post_bus)(summary, f"brief-{tid}", to=to, sender="swarm-intake")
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
    head = f"cwd: {h.get('cwd', '')}\nlane: {h.get('lane', 'any')}\n" + "".join(f"{k}: {h[k]}\n" for k in h if k not in ("cwd", "lane"))   # every option (where/run/collect/tier/priority) must reach each part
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
        fits = sorted((n for n in lanes if n != lane and (brief_limit(n, lanes) == 0 or brief_limit(n, lanes) >= size) and usable(n)),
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
    """A pinned lane skips load balancing and can use up one plan; a Devin lane is pinned for what it is (a browser)."""
    lane = (h.get("lane") or "any").strip()
    if lane == "any" or (load()["lanes"].get(lane) or {}).get("tool") == "devin": return ""
    return f"warning: pinned to {lane}, so it skips balancing between plans; use lane: any unless this lane is the point"

def artifact_warning(text):
    """Warn (never refuse) when a brief links a Claude artifact: a swarm job has no Claude sign-in and cannot open it."""
    m = re.search(r"claude\.ai/(?:public/)?artifacts?|claudeusercontent\.com", text or "")
    if not m: return ""
    return f"warning: brief links {m.group(0)}: a swarm job has no Claude sign-in and cannot open it; save the page's text or a screenshot to a file and name that path"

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
    from swarm.core import claim as _claim
    drain = _claim.draining(ROOT)   # a waiting restart is not a manual drain: `swarm resume` would call it off
    if drain: return "held: drain on (swarm resume)" if drain == "manual" else "held: a restart is waiting; only box jobs start until then"
    if not tid: return ""
    try:
        R = runner(); R.load_tried(); b = R.base(tid)
        lanes = {k for k, v in load()["lanes"].items() if not _claim.wrong_type(v, tid)}
        if lanes and lanes <= {*R.tried.get(b, ()), *R.fast_tried.get(b, ())}: return "held: every lane already tried it"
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
        files.sort(key=lambda p: (tiers[p], -prios[p], p.stat().st_mtime))
    except Exception:
        return ""
    ids = [p.stem for p in files]
    if tid not in ids: return ""
    pos = ids.index(tid) + 1
    if why := held_why(tid): return f"queue position {pos} of {len(ids)}, {why}"
    rate = drain_rate()
    if rate and rate * 2 >= ETA_MIN_JOBS:   # drain_rate counts over 2 h
        eta = pos / rate * 60
        return f"queue position {pos} of {len(ids)}, ETA ~{eta:.0f} min ({rate:.1f} jobs/h recent drain)"
    kind = "rv" if tid.startswith("rv") else "work"
    med = median_wait(kind)
    if med is None: return f"queue position {pos} of {len(ids)}, ETA unknown (too few finished jobs)"
    eta = pos * med / 60
    return f"queue position {pos} of {len(ids)}, ETA ~{eta:.0f} min (median wait {kind} {med / 60:.0f} min)"

def median_wait(kind, hours=168):
    """Median wait_s of finished jobs of this kind in the window, from telemetry."""
    p = db_path(ROOT)
    if not p.exists(): return None
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute("SELECT wait_s FROM jobs WHERE kind=? AND wait_s IS NOT NULL AND ended>=strftime('%Y-%m-%dT%H:%MZ','now','-" + str(hours) + " hours') ORDER BY wait_s", (kind,)).fetchall()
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
    """Id of a brief already queued, taken or done (done/ only when younger than 24 h) with the same cwd and the same first 3 non-header lines, else None. dirs limits the directories scanned (fill.py sweeps: a repeat its fresh() allows must not be refused by done/)."""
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

DRAIN_LIMIT = 600   # drain restart: wait this many seconds per pass for running jobs; never kills them (schedule.drain_limit_s overrides)

def service_age():
    """Seconds since the runner's service became active; endless when it is not running."""
    unit = _settings.get("ops.service_unit")
    us = sh("systemctl", "--user", "show", unit, "-p", "ActiveEnterTimestampMonotonic", "--value")
    active = sh("systemctl", "--user", "is-active", unit) == "active"
    return time.clock_gettime(time.CLOCK_MONOTONIC) - int(us) / 1e6 if active and us.isdigit() else float("inf")

def drain_limit():
    """Seconds a drain restart waits for running jobs to finish; schedule.drain_limit_s of the routing config, default 600."""
    try:
        v = (load().get("schedule") or {}).get("drain_limit_s")
        return max(0, int(DRAIN_LIMIT if v is None else v))
    except (OSError, ValueError, TypeError): return DRAIN_LIMIT

def restart_waits(since=None):
    """Taken jobs a restart would cut off: every job except a recorded box job the next runner adopts (Agent37 only). A job started during the drain holds it too until its record exists, and a box job with no record (other provider, group, or still setting up) is never skipped."""
    def cut(tid):
        return not runner().box_record(tid)
    return [f.stem for f in (ROOT / "taken").glob("*.md") if cut(f.stem)]

def drain_since():
    try: return (ROOT / "DRAIN").stat().st_mtime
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
    """A waiting restart is no longer wanted: `restart --now` came or already served it (pending file says now, or is gone), or `swarm resume` lifted DRAIN; a dead pending flag is ignored too."""
    pend = ROOT / ".restart_pending"
    if not pend.exists(): return True
    try: mode = pend_parse(pend)[0]
    except OSError: return True
    return mode == "now" or not (ROOT / "DRAIN").exists() or pend_dead(pend)

def drain_wait(limit=None):
    """DRAIN is up: wait up to the limit (default 10 min) for the jobs a restart would cut off; False means some still run."""
    lim = drain_limit() if limit is None else limit
    t0, since = time.time(), drain_since()
    while time.time() - t0 < lim:
        if overtaken(): break
        if not restart_waits(since): return True
        if subprocess.run(["systemctl", "--user", "is-active", _settings.get("ops.service_unit")], capture_output=True, text=True).stdout.strip() != "active": break   # service down: nothing will finish the jobs
        time.sleep(10)
    return not restart_waits(since)

def restart_unit(kind):
    """Timer name for a deferred restart ("later") or its retry ("retry", a second name while the first unit still exists), from the service unit so two installs under one user never share one."""
    return f"{_settings.get('ops.service_unit').removesuffix('.service')}-restart-{kind}"

def restart_later(secs, unit):
    """Run `swarm restart` once in secs seconds as a transient timer; returns systemd's error, "" when scheduled."""
    at = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(time.time() + secs))   # a clock time: every daemon-reload starts an --on-active countdown again, so it kept slipping (12-22)
    keep = [f"--setenv={k}={os.environ[k]}" for k in ("SWARM_ROUTING", "CRSS_HOME") if os.environ.get(k)]
    r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--on-calendar={at}", "--timer-property=AccuracySec=1s", f"--unit={unit}", *keep, str(tool("swarm", ROOT)), "restart"], capture_output=True, text=True)
    return "" if r.returncode == 0 else r.stderr.strip() or f"systemd-run exit {r.returncode}"

def restart_timers_stop():
    for kind in ("later", "retry"): subprocess.run(["systemctl", "--user", "stop", f"{restart_unit(kind)}.timer"], capture_output=True)

def restart(a):
    """One graceful restart, coalesced. Plain call drains: DRAIN on, running jobs finish up to drain_limit (10 min), then restart; --now keeps the old kill-and-requeue restart."""
    if a.no_restart: print(f"{_config.ROUTING_NAME} saved; takes effect at the next graceful restart (batch edits, then `swarm restart`)"); return
    pend = ROOT / ".restart_pending"   # coalesce: every request touches this; the first caller waits for 30 s of quiet, then ONE restart serves all edits saved before it
    now = getattr(a, "now", False)
    mode, pid, exp = pend_parse(pend) if pend.exists() else ("", None, None)
    pending = pend.exists() and pend_alive(pend)
    if pending and (not now or mode == "now"): pend.touch(); print("a restart is already pending; your edits go live with it"); return
    pend.write_text(("now\n" if now else "\n") + f"{os.getpid()} {int(time.time() + PEND_TTL)}\n")
    try:
        while time.time() - pend.stat().st_mtime < 30: time.sleep(5)
    except FileNotFoundError: print("another restart just served this one"); return
    wait = int(max(0, _settings.get("schedule.restart_min_gap_s") - service_age()))
    if wait > 0 and not getattr(a, "now", False):
        err = restart_later(wait, restart_unit("later"))   # the deferred restart drains when it fires
        pend.unlink(missing_ok=True)
        if err and "already" not in err: print("could not schedule the restart:", err[:200], "(--now to force)")
        else: print(f"restart scheduled in {wait // 60} min" if not err else "a restart is already scheduled; your edits go live with it", "(--now to force)")
        return
    manual_drain = (ROOT / "DRAIN").exists() and (ROOT / "DRAIN").read_text(errors="replace").strip() != "restart"
    if getattr(a, "now", False):
        drained = True   # --now keeps the current behaviour: restart at once, jobs are saved and requeued
    else:
        if not (ROOT / "DRAIN").exists(): (ROOT / "DRAIN").write_text("restart\n")   # the tick clears a leftover of ours, never one the operator set
        drained = drain_wait()
        if overtaken():
            if pend.exists() and pend_parse(pend)[0] != "now": pend.unlink(missing_ok=True)
            print("DRAIN was lifted while this restart waited, or another restart served it; standing down"); return
        if not drained:
            left = len(restart_waits(drain_since()))
            restart_timers_stop()
            err = restart_later(60, restart_unit("later")) and restart_later(60, restart_unit("retry"))
            pend.unlink(missing_ok=True)
            print(f"{left} host job(s) still running; graceful restart deferred, DRAIN kept" + (f" (retry not scheduled: {err[:160]})" if err else ""))
            return
        print("drained")
    restart_timers_stop()   # this restart serves it; a later one would kill jobs again
    subprocess.run(["systemctl", "--user", "restart", _settings.get("ops.service_unit")])
    if not manual_drain: (ROOT / "DRAIN").unlink(missing_ok=True)   # the new service takes briefs again at once; a manual `swarm drain` stays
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
    home = pathlib.Path.home() / ".cache" / "swarm-ask"
    home.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d%H%M%S")
    tid = f"ask-{stamp}"
    while any((ROOT / d / f"{tid}.md").exists() for d in ("queue", "taken", "done")):
        stamp = stamp + "x"
        tid = f"ask-{stamp}"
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
        if total and running >= total: return f"{base}, swarm full {running}/{total}"
        caps = {k: v.get("cap") or 0 for k, v in lanes_conf.items() if (v.get("cap") or 0) > 0}
        if caps and all(run.get(k, 0) >= cap for k, cap in caps.items()): return f"{base}, lanes full"
        if not boxes: return base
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
    if getattr(a, "providers", False) and not ids:
        print("\n".join(provider_table(conf, running_by_lane(conf)))); return
    if getattr(a, "json", False) and not ids:
        snap = sr.snapshot(ROOT, conf); snap["providers"] = provider_entries(conf, running_by_lane(conf))
        print(json.dumps(snap, indent=1)); return
    if ids:
        lr = _ready; lr.ROOT = ROOT; rows = latest_rows_all(); out = []
        for tid in ids:
            c = rows.get(tid)
            queued = (ROOT / "queue" / f"{tid}.md").exists()
            why = held_why(tid) if queued else ""
            if not c: out.append({"id": tid, "note": queue_eta(tid) or "no STATUS row"}); continue
            show = [x if i != 3 or x != "no_work" else "NOWORK" for i, x in enumerate(c[:7])]
            out.append({**dict(zip(("time", "lane", "id", "status", "detail", "run", "log"), show)), "rv": lr.verdict('rv', tid) or '-', "rv2": lr.verdict('rv2', tid) or '-', **({"held": why} if why else {})})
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
    print(f"queue {sum(q.values())} ({', '.join(f'{k} {v}' for k, v in q.most_common())})  load {open('/proc/loadavg').read().split()[0]}  up since {sh('systemctl', '--user', 'show', _settings.get('ops.service_unit'), '-p', 'ActiveEnterTimestamp', '--timestamp=utc').split('=', 1)[-1]}")
    print(sr.saved_work_disk(ROOT))
    try: print("\n".join(l for l in (ROOT / "PULSE.md").read_text(errors="replace").splitlines() if l.startswith(("done but not landed", "-- weekly better?"))))   # pulse lines the status read needs
    except (OSError, StopIteration): pass
    for line in (held_why(), host_hold_line(conf, ROOT, q, run), queue_waits_line(ROOT)):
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
        bl, why = probe.boost_line(v), lane_why(lane, v, bounds=conf.get("bounds", {}).get(lane))
        mis = needs.lane_missing(v)
        if mis: why = "  ".join(filter(None, (why, f"unusable: missing {mis[0]} (install: {mis[1]})")))
        print(f"{lane:9} {run[lane]}/{v['cap']:<6} {c['ok']:<3} {c['stop']:<4} {c['fail']:<4} {c['requeue']:<7} {(100 * c['ok'] // done if done else 0):>3}%" + ("  RED" if bad else "") + (f"  {bl}" if bl else "") + (f"  {why}" if why else ""))
    print(free_pool_line(conf, run))
    print(feed.status_line(R, ROOT)); print(_feedback.feedback_line(ROOT))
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
    if full: print(f"outage rows 2 h: {sum(1 for r in rows if r[3] == 'outage')}; rate-limit waits 2 h: {sum(1 for r in rows if r[3].startswith('rate'))}; graceful stop/requeue rows 2 h: {requeue}; resumed attempts (-cont starts) 2 h: {resumed_attempts(rows)}; restart kills 2 h: {len(ages)} ({sum(a >= 600 for a in ages)} over 10 min)")

ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,80}")
def id_err(tid):
    return "" if ID_RE.fullmatch(tid or "") and "--" not in tid else f"bad id {tid!r} must match ^[a-z0-9][a-z0-9._-]{{2,80}}$ with no '--'"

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
    for w in filter(None, [pin_warning(h), artifact_warning(text), _brief.deliverable_warning(text), ask_warning(f.stem, h, text), *overlap_warnings(text, f.stem)]): print(w)

def ask_warning(tid, h, text):
    """campaign's missing-ask warning; silent when no table of asks (site.asks_file) is set, as there is no ask to name."""
    return _campaign.ask_warning(tid, h, text) if _settings.get("site.asks_file") else ""

def with_headers(text, flags):
    """The brief with these header lines set, cwd and lane first; a flag wins over a line that says something else."""
    h, body = _brief.parse_headers(text)
    h.update(flags)
    keys = [k for k in ("cwd", "lane") if k in h]
    return "".join(f"{k}: {h[k]}\n" for k in keys + [k for k in h if k not in keys]) + body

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
    if (e := id_err(tid)): sys.exit(e)
    from swarm.core import claim as _claim
    try: text = _claim.normalize_text(text)
    except ValueError as e:
        why = brief_reason.named(str(e)); print(bounce(tid, [why], text), file=sys.stderr); sys.exit("add rejected:\n  " + why)
    if a.file and flags: text = with_headers(text, flags)   # after the rewrite: a header put above frontmatter or a BOM would hide the file's own
    text = brief_reason.repair_cwd(text, tid)
    text, lifted = brief_reason.lift_headers(text)
    if lifted: print(f"fixed: {', '.join(lifted)} stood below a line that is no header; moved up")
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
    hits, unsafe = privacy.privacy_scan(text), privacy.privacy_unsafe(text)
    if unsafe:
        src_hits = privacy.privacy_unsafe(pathlib.Path(a.file).read_text()) if a.file else []
        for ln, n in src_hits or unsafe: print(f"{a.file or tid}:{ln}: private {n} (value withheld)", file=sys.stderr)
        print("  fix: rewrite without the literal key/token; name the secret by path or env var", file=sys.stderr)
        sys.exit("add rejected: private literal key/token in the text; rewrite without it")
    if hits:
        text = privacy.mark_private(text)
        for ln, n in dict.fromkeys(hits): print(f"private {a.file or tid}:{ln} {n} (value withheld)")
        if removed := sorted(k for k, v in load().get("lanes", {}).items() if v.get("privacy") != "any"):
            print(f"private marking removes public-only lanes: {', '.join(removed)}")
    text, notes = brief_fix(text, tid)
    for n in notes:
        print("fixed: " + n)
        brief_note("split" if not text and n.startswith("oversized") else "auto-fixed", tid, n)
    if not text: print(f"queued numbered parts for {tid}"); return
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
    if twin := queued_twin(h, body, tid): sys.exit(f"add rejected: same cwd, headers and task text as queued/taken brief {twin}; not queued")
    if dup := dup_of(h.get("cwd", ""), body, ROOT): print(f"warning: same cwd and opening lines as {dup}; queue only if this is a new task")
    for w in (pin_warning(h), artifact_warning(text), _brief.deliverable_warning(text), ask_warning(tid, h, text)):
        if w: print(w)
    if getattr(a, "replace", None):
        try: cmd_cancel(argparse.Namespace(id=a.replace, why=f"replaced by {tid}"))
        except SystemExit as e: print(f"warning: {a.replace} not stopped ({e}); queueing {tid} anyway")
    if tid.startswith(("rv", "rv2")) and _reviews._RETRY_ROUND.search(tid):
        sibs = _reviews.running_review_siblings(tid, cwd0 or "", ROOT)
        if sibs:
            sys.exit(f"add rejected: review still running: {', '.join(sibs[:3])}; one review per change, never paired")
    (ROOT / "queue").mkdir(parents=True, exist_ok=True)   # a new state folder has none yet
    tmp = ROOT / "queue" / f".{tid}.tmp"; tmp.write_text(text); tmp.rename(ROOT / "queue" / f"{tid}.md")
    extra = queue_eta(tid)
    print(f"queued {tid} (lane {h.get('lane', 'any')}, {len(text)} bytes)" + (f"; {extra}" if extra else ""))
    if line := host_only_line(tid, h, body): print(line)
    print(recipient.wake_line(text))

def host_only_line(tid, h, body):
    """The one-line host-only reason `swarm add` and `swarm show` both print; '' when a box can take the brief."""
    try:
        fn = getattr(runner(), "host_only_reason", None)
        return offload.host_why_line(fn(tid, _brief.options(h), (h.get("cwd") or "").strip(), body)) if fn else ""
    except Exception: return ""

def cmd_cancel(a):
    """Stop ID in any state (12-24): a queued brief drops, a running one is stopped."""
    tid = _id(a); why = re.sub(r"\s+", " ", a.why).strip()
    if id_err(tid) or not why: sys.exit("cancel: need a valid ID and --why TEXT")
    _queue.cancel(ROOT, tid, why, drop_queued=lambda i, w: cmd_drop(argparse.Namespace(id=i, why=w)), scope_name=lambda i: runner().scope_name(i))

def cmd_drop(a):
    tid = _id(a); why = re.sub(r"\bmoved-to:", "superseded-by:", re.sub(r"\s+", " ", a.why).strip())
    if re.fullmatch(r"[\w.-]+", tid) is None or not why: sys.exit("drop: need a valid ID and --why TEXT")
    _d, _p, text = brief_lookup(tid, "queue", "done", "queue-parked", "taken")
    _queue.drop(ROOT, tid, why, header=header(text)[0] if text else {}, place_of=brief_place,
                db_path=lambda: _telemetry.db_path(ROOT), tidy_reap=lambda *a, **k: _ops().tidy_reap(*a, **k),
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
        diff = lr.git(str(w), "diff", "--stat", f"{base}..{br}") or "(no changes)"
        if not as_json: print(f"{tid}: {br} vs {base}\n" + diff)
        if getattr(a, "dry", False):
            if as_json: print(json.dumps({"id": tid, "branch": br, "base": base, "state": "dry", "diff": diff}))
            return
    out = subprocess.run(_swarm("land-ready"), capture_output=True, text=True).stdout
    ready_path(ROOT).write_text(out)
    nready = sum(1 for l in out.splitlines() if l.endswith("READY") or "\tREADY\t" in l)
    if as_json: print(json.dumps({"state": "ok", "ready": nready, "rows": len(out.splitlines()), **({"id": tid} if tid else {})}))
    else: print(f"LAND_READY: {nready} READY of {len(out.splitlines())} branches")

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


def cmd_doctor(a):
    """No lane: every outside program, found or missing with its install command (--install installs the missing ones here).
    With lanes: one real call each, 3 s apart; prints ok or the exact error tail."""
    as_json = bool(getattr(a, "json", False))
    if getattr(a, "install", False):
        raise SystemExit(1 if needs.install(load()["lanes"], a.all, a.dry_run) else 0)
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
        if mis := needs.lane_missing(v): _fail(f"doctor: lane {lane} is missing {mis[0]}: {mis[1]}", 2)
        kind = tools.of(v); env = dict(os.environ)
        if "key" in v: env.update(runner().pool_env(v)); env.pop("OPENCODE_API_KEY", None)
        try: cmd = kind.ask(tools.Job(kind, v, q, cwd=d, limit=100, env=env, swarm=str(tool("swarm", ROOT))))
        except tools.Done as e: cmd = [sys.executable, "-c", f"raise SystemExit({e.detail!r})"]
        t, answered = time.time(), None   # an error on stderr with exit 0 is no answer
        try: r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, env=env, cwd=d); out, rc = (r.stdout + r.stderr).strip(), r.returncode; answered = re.search(r"\bok\b", r.stdout.replace(q, ""), re.I)
        except subprocess.TimeoutExpired: out, rc = "timeout 120 s", 124
        except OSError: out, rc = f"cannot run {cmd[0]}; install it or set lanes.{lane}.bin", 127
        ok = rc == 0 and bool(answered); bad = bad or not ok
        results.append({"lane": lane, "ok": ok, "rc": rc, "seconds": round(time.time() - t), "output": re.sub(r"\s+", " ", out[-300:]) if not ok else out})
        if not as_json: print(f"{lane:9} {'ok' if ok else 'FAIL rc=' + str(rc)} {time.time() - t:.0f}s" + ("" if ok else "  " + re.sub(r"\s+", " ", out[-300:])))
        time.sleep(3)
    if as_json: print(json.dumps({"lanes": results, "ok": not bad}))
    if bad: raise SystemExit(1)

def lane_rate(rows, lane):
    """(success, done) in the window using the shared success definition; restart kills (rc=-9/-15) and requeues are not the lane's fault."""
    status_success = _telemetry.status_success
    rs = [r for r in _history.once_per_run(rows) if r[1] == lane and r[2] != "-" and (r[3] in ("ok", "reviewed", "noop", "no_work") or r[3].startswith("fail")) and not re.search(r"rc=-(9|15)\b", r[3])]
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
    if d.exists() and not waiting and time.time() - d.stat().st_mtime > (300 if ours else MANUAL_DRAIN_S) and not (restart_waits(drain_since()) if ours else any((ROOT / "taken").glob("*.md"))): d.unlink(); print("stale DRAIN cleared")
    try: lr_old = time.time() - ready_path(ROOT).stat().st_mtime > 2700
    except OSError: lr_old = True
    if lr_old: cmd_land(a)
    if shutil.which(nudge.CRSS): cmd_nudge(a)
    if _settings.get("sandbox.ssh.mirror_list"): mirror.tick_sync(ROOT, tool("scripts/box/mirror_sync.py", ROOT))
    stuck = len((ROOT / "STUCK.md").read_text().strip().splitlines()) if (ROOT / "STUCK.md").exists() else 0
    if stuck > st["stuck"]:
        bus = _config.site_path("bus")
        if bus: recipient.run_notice(["python3", str(bus), "post", "--idempotency-key", f"swarm-stuck-{stuck}", "--sender", "swarm-tick", "--recipient", recipient.bus_recipient(_config.site("launcher")), "--kind", "report", "--summary", f"swarm: STUCK list now {stuck} (was {st['stuck']}); see STUCK.md"], strict=True, cwd=bus.parents[1], capture_output=True)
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
    ops_loop = _ops()
    text = ops_loop.write_daily_digest()
    if getattr(a, "print_out", False):
        print(text)
    else:
        print(f"wrote DIGEST.md, PULSE.md and reports/DIGEST_{time.strftime('%F', time.gmtime())}.md")

def cmd_sql(a):
    """Read-only SELECT on the telemetry DB (jobs, lands, lane_hist, views v_provider, v_speed, v_cost, v_plan_use, v_failures, v_coverage, lane_day, lane_model_day, lane_hour); tab-separated with a header."""
    views.sql_view(_telemetry, "sql", a.query, as_json=getattr(a, "json", False))

def cmd_study(a):
    """The token-usage study and rework per UTC day, then the north star per operator-zone day (tokens per landed job, n, coverage)."""
    d = getattr(a, "days", 7) or 7; views.study_view(_telemetry, d); print("\n".join([*reports.north_star_lines(days=d, tele=_telemetry), reports.rework_line(d)]))

def cmd_telemetry(a):
    """swarm telemetry backfill [--dry-run] | swarm telemetry export --hours 48 [--out FILE]: fill old rows; public JSON export."""
    if getattr(a, "action", None) == "export":
        try: data = _telemetry.export(hours=getattr(a, "hours", 48) or 48, out=getattr(a, "out", None), root=a.root, db=a.db)
        except Exception as e: sys.exit(f"swarm telemetry export: {type(e).__name__}: {e}")
        if not getattr(a, "out", None): print(json.dumps(data, indent=2))
        return
    rep = _telemetry.backfill(dry=a.dry_run, root=a.root, db=a.db)
    for c, (before, after) in rep.pop("nulls").items(): print(f"{c}\t{before}\t{after}")
    print(" ".join(f"{k}={v}" for k, v in rep.items()))

def cmd_ab(a):
    """On vs off for one lane lever over the last 24 h (settings_summary): swarm ab LANE boost|speed|variant|model|surge (lane any = all lanes)."""
    if a.lane not in ("any", "all", "*", *load()["lanes"]): _fail(f"ab: unknown lane {a.lane!r} (lanes: any, {', '.join(sorted(load()['lanes']))})")
    views.ab_view(_telemetry, a.lane, a.lever, as_json=getattr(a, "json", False))

def cmd_stats(a):
    """The article numbers as one JSON object, read-only, for the MCP server: settings_summary rows (provider/lane, model and each lever) plus `results`, every finished attempt split complete / waiting / replaced / not done. swarm stats [--window 7d] [--lane L] [--lever X]."""
    print(scorecard.merged_rate()) if a.merged else views.stats_view(_telemetry, scorecard.SUMCOLS, a.window, a.lane, a.lever)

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

def cmd_unlanded(a): unlanded.print_rows(ROOT, fresh=bool(getattr(a, "fresh", False)))

def cmd_unlanded_rv(_):
    """Dry run of the reviewer-branch land rule: what the train would take, changed by nothing."""
    from swarm.core import config as _cfg
    from swarm.core.landing import restack, ready as _ready
    cfg = (_cfg.load() or {}).get("landing") or {}
    repos = restack.landing_repos(cfg, ROOT)
    rows = _ready.rv_land_candidates(ROOT, repos, None)
    print("\t".join(("branch", "repo", "ahead", "rv", "rv2")))
    for r in rows: print("\t".join(str(x) for x in (r[1], r[0], r[2], r[3], r[4])))
    print(f"count: {len(rows)} reviewer branches the rule would land")

def cmd_ls(a):
    out = views.job_list(ROOT)
    if getattr(a, "json", False): print(json.dumps(out))
    else:
        print("\t".join(["id", "lane", "state", "wait", "run"]))
        for e in out: print("\t".join("-" if e[k] is None else str(e[k]) for k in ("id", "lane", "state", "wait", "run")))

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
    try: r = subprocess.run([*shlex.split(editor), str(p)])   # EDITOR may carry arguments ("code --wait")
    except (OSError, ValueError, IndexError) as e: sys.exit(f"edit: cannot run EDITOR {editor!r}: {getattr(e, 'strerror', None) or e}")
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
    drops = _ops().drops_audit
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
    print(_archive.render(_archive.scan(root, _telemetry.db_path(root), apply=a.apply)), end="")

def _asks_file():
    """The table of asks that campaign ids name: site.asks_file, else ASKS.md in site.ledger; a file that is not there reads as empty."""
    return _settings.path("site.asks_file") or pathlib.Path(_config.site("ledger") or ROOT / "ledger").expanduser() / "ASKS.md"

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
    """File swarm feedback into FEEDBACK.tsv, close KEY with evidence, or list open and dropped rows."""
    raw = a.text; args = list(raw) if isinstance(raw, (list, tuple)) else ([raw] if raw else [])
    if args and args[0] == "close":
        if len(args) != 2: sys.exit("feedback close: needed KEY")
        try: row = _feedback.fb_close_row(ROOT, args[1], sha=getattr(a, "sha", None), stale_reason=getattr(a, "stale_reason", None))
        except (KeyError, ValueError) as exc: sys.exit(f"feedback close: {exc}")
        print(f"fb-{row[0]} {row[4]}" + (f" merge {row[10]}" if row[4] == "landed" else f": {row[9]}")); return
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
            print(f"queued {tid} (lane any, {len(prompt)} bytes); " + ("do not poll, its completion wakes you (site.bus or site.session_cli)" if wakes else f"follow it with: swarm wait {tid}")); return
        out, errout, rc, errmsg = ask_run_lane(lane, prompt, scratch)
        if errmsg: sys.exit(errmsg)
        answer = out.strip()
        if rc != 0 or not answer:
            tail = re.sub(r"\s+", " ", (errout or out or "")[-400:])
            sys.exit(f"ask {lane} rc={rc} {tail}" if tail else f"ask {lane} rc={rc} empty reply")
        tokens = ask_usage_tokens(out + errout); cost = ask_cost_usd(out + errout, lane, tokens)
        print("\n".join(answer.splitlines()[:max_lines])); print(f"lane={lane} tokens={tokens} cost={cost:.6f}")
    finally: shutil.rmtree(scratch, ignore_errors=True)

ACTS = {"a37-watch", "add", "ask", "caps", "cancel", "costbench", "doctor", "flyrouter-guard", "fill", "fw-meter", "groom", "hamster-feed", "landed-verify", "meter", "model", "nudge", "reap", "restart", "run", "send", "spawn", "tick", "tidy", "train", "tune"}

READS = {"config", "search", "land-ready", "lint-brief", "sql", "ab", "stats", "fails", "study", "news", "wait", "peek", "queue", "ls", "show", "bench"}

def acts(a):
    """True when this command line changes something a copy of the code must leave alone: anything outside its own state
    directory, and everything but a read when that directory (SWARM_ROOT) belongs to an installed swarm."""
    if (ROOT / "current").exists() and a.cmd not in READS and not getattr(a, "dry_run", False) and not getattr(a, "dry", False): return True
    return {"caps": lambda: bool(a.pairs), "wait": lambda: a.on_done, "ops": lambda: not a.dry, "deploy": lambda: (CODE / ".git").is_file(),
            "landed-verify": lambda: a.apply, "doctor": lambda: bool(a.lanes), "drops": lambda: a.requeue and not a.dry_run}.get(a.cmd, lambda: a.cmd in ACTS and not getattr(a, "dry_run", False))()

READS_TELEMETRY = {"ab", "bench", "fails", "pulse", "sql", "stats", "study"}

# Commands that work one provider's account: not listed, and one line instead of a run, until that provider is configured.
NEEDS = {"hamster-feed": ("tool", "hamster"), "fw-meter": ("gateway", "fireworks"), "flyrouter-guard": ("gateway", "flyrouter"), "a37-watch": ("sandbox", "agent37")}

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

def _own_command(word, args):
    """Run a command of site.passthrough in place of this process; a word nobody knows ends in one line."""
    if cmd := _settings.get("site.passthrough").get(word):
        cmd = [os.path.expanduser(x) for x in ([cmd] if isinstance(cmd, str) else cmd)]
        try: os.execvp(cmd[0], [*cmd, *args])
        except OSError as e: sys.exit(f"swarm {word}: cannot run {cmd[0]} ({e.strerror}); see site.passthrough")
    if need := _unmet(word):
        only_installed(f"swarm {word}")
        sys.exit(f"swarm {word}: needs {need} in {_config.active_path()}")
    if word and not word.startswith("-") and word != "hamster" and word not in {n for row in COMMANDS for n in row[0].split()}:
        sys.exit(f"swarm: no command {word!r}; swarm --help lists them, site.passthrough in {_config.active_path()} adds your own")

def main():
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

def _arg(p, spec):
    if isinstance(spec, str):
        if spec.startswith("--") and spec.endswith("!"): p.add_argument(spec[:-1], action="store_true")
        elif not spec.startswith("-") and spec[-1] in "*+?": p.add_argument(spec[:-1], nargs=spec[-1])
        else: p.add_argument(spec)
    else:
        name, kw = spec; p.add_argument(name, **kw)

FLAG = lambda **kw: {"action": "store_true", **kw}
INT = lambda d, **kw: {"type": int, "default": d, **kw}

def cmd_run(_=None):
    """The queue runner, what the service unit starts."""
    runner().main()

def cmd_ops(a):
    """One maintenance pass (core duties, or only landing or lane caps); its module reads --dry from the command line."""
    _ops().cli([f"--{k}" for k in ("train", "tune", "dry") if getattr(a, k)])()

def cmd_fill(a):
    """Queue standing repo work."""
    importlib.import_module(FILL).main(a.round, a.kinds)

def cmd_land_ready(_):
    for r in _ready.rows(_ready.listed_repos(load().get("landing", {}), ROOT)): print("\t".join(r[:7]))

def cmd_sync_public(_):
    raise SystemExit(importlib.import_module("swarm.addons.sync_public").main())

COMMANDS = [
    ("run", "the queue runner in the foreground (what the service unit starts)", cmd_run, ()),
    ("status", "the hourly read: queue, lanes vs caps, ok/fail 2 h, READY, STUCK; with ID: that job's row plus its rv verdict; --json: machine-readable snapshot (STATUS_NOW.json)", cmd_status,
     ("ids*", "--json!", "--providers!", ("--all", FLAG(help="full detail; the default read is short")))),
    ("costbench", "read provider usage and balances into provider_costs.tsv and SPEED.tsv (hourly)", cmd_costbench, ()),
    ("pulse now", "one-screen swarm picture (alias: now); --json | --lane X | --hours N", cmd_pulse,
     ("--json!", "--lane", ("--hours", INT(24)))),
    ("quota-pulse", "quota pulse: each lane's windows, used %%, target, next reset and meter age", cmd_quota_pulse, ()),
    ("digest", "write DIGEST.md and PULSE.md (zero model tokens); --print outputs the digest", cmd_digest,
     (("--print", {"dest": "print_out", "action": "store_true"}),)),
    ("tokens", "write the token and quota report (timer duty): swarm tokens --out FILE [--today D] [--days N] [--no-transcripts] [--db F]", cmd_tokens,
     ("--db", "--out", "--today", "--days", "--no-transcripts!")),
    ("meter", "operator meter update: swarm meter LANE reset | used=NN", cmd_meter, ("lane", "action")),
    ("add", "validate and queue a brief", cmd_add,
     ("file?", "--repo", "--task", "--lane", "--where", "--run", "--model", "--id", "--by",
      ("--priority", {"type": int, "help": "priority: INT (default 5, higher first)"}),
      ("--replace", {"help": "lint FILE, cancel job ID, then queue FILE (nothing changes when the lint fails)"})),
      {"epilog": TEMPLATE, "formatter_class": argparse.RawDescriptionHelpFormatter}),
    ("spawn", "queue a brief NAME-first, same as add: spawn NAME FILE|- (or NAME --repo R --task T); existing NAME prints its state, exit 0", cmd_spawn,
     ("name", "file?", "--repo", "--task", "--lane", "--where", "--run", "--model", "--id", "--by", "--json!",
      ("--priority", {"type": int, "help": "priority: INT (default 5, higher first)"}),
      ("--replace", {"help": "lint FILE, cancel job ID, then queue FILE (nothing changes when the lint fails)"})),
      {"epilog": TEMPLATE, "formatter_class": argparse.RawDescriptionHelpFormatter}),
    ("lint-brief", "check a brief file before dropping it (exit 1 + reason)", cmd_lint, ("file",)),
    ("cancel", "stop a job in any state (queued, running, on a box) and finish it without a requeue", cmd_cancel, ("id", ("--why", {"required": True}))),
    ("drop", "move a queued brief to done/ and write a dropped STATUS row", cmd_drop,
     ("id", ("--why", {"required": True, "help": "dup-of:<id|branch>, landed:<sha>, superseded-by:<id|branch> (or moved-to:<id>), 'operator: <reason>', 'void: <reason>' or rejected:<wrong|incomplete|tests-fail|off-brief|bloat|bad-brief>"}))),
    ("reap", "drop a queued brief NAME-first, same as drop: reap NAME --why TEXT [--json]", cmd_reap, ("name", ("--why", {"required": True}), "--json!")),
    ("land", "refresh the land-ready list; `swarm land ID --dry` shows the diff stat that would merge", cmd_land, ("id?", "--dry!", "--json!")),
    ("nudge", "tell owners about stale READY branches (site.session_cli); `swarm nudge ID TEXT` follows up a job with its submitter", cmd_nudge, ("id?", "text*", "--json!")),
    ("train", "the landing pass (timer duty)", cmd_train, ("--dry!",)),
    ("tune", "the lane cap pass (timer duty)", cmd_tune, ("--dry!",)),
    ("ops", "one full maintenance pass, for real; --train or --tune runs only that part, --dry prints what it would do", cmd_ops, ("--train!", "--tune!", "--dry!")),
    ("fill", "queue standing repo work: swarm fill [ROUND] [KIND,KIND]", cmd_fill, ("round?", "kinds?")),
    ("land-ready", "print the branches waiting to land, one tab-separated row each", cmd_land_ready, ()),
    ("sync-public", "copy main to the public mirror when it changed (timer duty)", cmd_sync_public, ()),
    ("hamster-feed", "queue review briefs for the hamster lane (timer duty)", cmd_hamster_feed, ()),
    ("drain", "stop new starts", cmd_flag, ()),
    ("resume", "allow starts again", cmd_flag, ()),
    ("caps", "show lane caps, or set them: swarm caps LANE=N ...", cmd_caps, ("pairs*", "--no-restart!", "--json!")),
    ("model", "set a lane's model: swarm model LANE=MODEL", cmd_model, ("pair", "--no-restart!", "--json!")),
    ("restart", "the one graceful restart after batched edits (drain: no new starts, waits for running jobs; never kills them)", cmd_restart,
     (("--now", FLAG(help="restart at once, no drain and schedule.restart_min_gap_s does not hold it (kills running jobs; work is kept)")), "--json!")),
    ("config", "every optional setting with its value and meaning: swarm config [WORD] filters, --check validates the file", cmd_config,
     (("prefix", {"nargs": "?", "default": ""}), "--check!", "--json!", "--reference!")),
    ("doctor", "outside programs, found or missing (--install, --all, --dry-run); with a lane, one real call that quotes the exact error", cmd_doctor, ("lanes*", "--json!", "--install!", "--all!", "--dry-run!")),
    ("sql", "read-only SELECT on the telemetry DB: swarm sql 'SELECT * FROM lane_day'", cmd_sql, ("query", "--json!")),
    ("telemetry", "swarm telemetry backfill [--dry-run] | export --hours 48 [--out FILE]", cmd_telemetry,
     (("action", {"choices": ("backfill", "export")}), "--dry-run!", ("--hours", INT(48)), "--out",
      ("--root", {"help": "swarm dir to read"}), ("--db", {"help": "telemetry db to read/write"}))),
    ("ab", "on vs off for one lane lever, last 24 h: swarm ab LANE boost", cmd_ab, ("lane", ("lever", {"help": "boost | speed | variant | model | surge"}), "--json!")),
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
    ("tick", "one housekeeping round: landing, status and the maintenance pass (run it every 30 min)", cmd_tick, ("--json!",)),
    ("wait", "block until ID... finishes; exit 0 ok / 1 failed with the verdict line, 2 on --timeout; --on-done detaches and is woken by done_push", cmd_wait,
     ("ids+", ("--timeout", INT(None)), "--json!", ("--on-done", {"dest": "on_done", "action": "store_true"}))),
    ("peek", "last lines of a job's output log: swarm peek ID [LINES]", cmd_peek, ("id", ("lines", {"nargs": "?", "type": int}))),
    ("send", "send TEXT to a session: NAME job (batch jobs get a swarm add hint): swarm send ID TEXT...", cmd_send, ("id", "text*")),
    ("queue", "queued-brief counts: swarm queue --by", cmd_queue, ("--by!",)),
    ("unlanded", "list done-but-not-landed work (id, repo, branch, age, verdict, reason), including reviewer branches holding code", cmd_unlanded, ("--fresh!",)),
    ("unlanded-rv", "dry run: reviewer branches with a land verdict the train would land (fix/drop never), changes nothing", cmd_unlanded_rv, ()),
    ("ls", "jobs across queue, taken and done: swarm ls [--json]", cmd_ls, ("--json!",)),
    ("show", "one job: state/lane/branch/age: swarm show ID", cmd_show, ("id",)),
    ("edit", "open a queued brief in place ($EDITOR) and re-lint: swarm edit ID", cmd_edit, ("id",)),
    ("bump", "queue priority: swarm bump ID [N] writes pri: N (higher first, ties by age)", cmd_bump, ("id", "n?")),
    ("ask", "run one prompt read-only on the first healthy lane of a class: swarm ask [--public] [--lane scan|review|plan] [--max-lines N] [--timeout S] PROMPT_FILE", cmd_ask,
     ("prompt_file", ("--public", FLAG(help="the prompt holds nothing private: public-only lanes may take it")),
      ("--lane", {"choices": ("scan", "review", "plan"), "default": "scan"}), ("--max-lines", INT(40)), ("--timeout", INT(60)))),
    ("search", "web search through the API in search.url: swarm search QUERY...", cmd_search, ("query+",)),
    ("fw-meter", "timer duty: read the Fireworks plan meter", cmd_fw_meter, ("--root",)),
    ("flyrouter-guard", "timer duty: on any FlyRouter charge turn that lane off and tell the operator", cmd_flyrouter_guard, ()),
    ("a37-watch", "timer duty: log Agent37 balance, boxes and job counts, then run the care checks", cmd_a37_watch, ()),
]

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
    a = p.parse_args()
    if acts(a): only_installed(f"swarm {a.cmd}")
    if a.cmd in READS_TELEMETRY: _telemetry.ready()
    a.f(a)


if __name__ == "__main__":
    main()
