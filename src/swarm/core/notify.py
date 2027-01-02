"""Outgoing message filter, READY-branch nudge and completion push."""
import logging
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import pwd
import re
import sqlite3
import subprocess
import sys
import threading
import time

from swarm.core import config as _config, settings, brief as _brief, history as _history, notify_batch as batch
from swarm.core import paths as _paths
from swarm.core import task
from swarm.core.landing import state as landing_state
from swarm.core.paths import ROOT, json_load, json_save


def git(cwd, *args, timeout=30):
    """(returncode, stdout.strip()) for git; (124, "") when git cannot run."""
    r = landing_state.git_proc(cwd, *args, timeout=timeout, errors="strict", stdin=subprocess.DEVNULL, unavailable=subprocess.CompletedProcess(args, 124, "", "git unavailable"))
    return r.returncode, r.stdout.strip()

def git_text(cwd, *args, timeout=30):
    """Trimmed stdout of a successful read-only git command, else ''."""
    rc, out = git(cwd, *args, timeout=timeout)
    return out if rc == 0 else ""

def notify_load(path, default=None): return json_load(path, default)

def notify_save(path, data, indent=None): json_save(path, data, indent=indent, sort_keys=False)

def crss_live(crss=None, run_notice=None, timeout=5):
    """(names, records) from crss ls --json; no-arg call shares records with nudge and returns names."""
    flat = crss is None and run_notice is None
    if flat: crss, run_notice, timeout = CRSS, globals()["run_notice"], CALL_TIMEOUT_S   # the module's guarded runner, not the parameter
    if not crss: return None if flat else (None, None)
    try:
        r = run_notice([crss, "ls", "--json"], strict=True, capture_output=True, text=True, timeout=timeout)
        data = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError): return None if flat else (None, None)
    if not isinstance(data, list): return None if flat else (None, None)
    names = {x.get("name") for x in data if isinstance(x, dict) and x.get("name")}
    if flat: HOOKS["nudge"]._LIVE[0] = data; return names
    return names, data

_KEY_CACHE = {}   # session_cli -> whether its send takes --key (checked once)

def _has_key(crss, run_notice):
    """True when the session tool takes `send --key`; other programs keep the old unkeyed send."""
    if crss in _KEY_CACHE: return _KEY_CACHE[crss]
    supported = None
    try:
        r = run_notice([crss, "--help"], strict=False, capture_output=True, text=True, timeout=2)
        out = (r.stdout or "") + (r.stderr or "")
        if "--key" in out: supported = True
        elif re.search(r"(?i)(usage|crss\s+send|send NAME)", out): supported = False
    except (OSError, subprocess.TimeoutExpired):
        pass
    if supported is None: supported = "crss" in os.path.basename(str(crss)).lower()
    _KEY_CACHE[crss] = supported
    return supported

UNVERIFIED = "unverified"   # truthy: pasted and Enter pressed, the turn not seen yet; not delivery either, so the bus row stays unread
LOUD_RX = re.compile(r"(?i)(?<![\w-])(?:(?:fail(?:ed)?|stuck|fix first)(?![\w-])|operator:)")   # a notice that names a failed, stuck, fix-first or operator-dropped job pastes at once
LOUD_CAMP_RX = re.compile(r"(?i)(?:\bstuck\b|fix first|operator:|fail(?:ed)?:)")   # campaign rows: the same loud tokens, punctuated or attached

def box_holds(crss, run_notice, session, msg, timeout):
    """True when msg is still unsent in the input box (a swallowed Enter): the next send then presses Enter only."""
    try: r = run_notice([crss, "peek", session, "200"], strict=True, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired): return False
    pane = re.sub(r"\x1b\[[0-9;]*m", "", re.sub(r"\x1b\[2m[^\x1b]*", "", str(r.stdout)))   # dim text is a suggestion, not input
    boxes = re.findall(r"^❯(.*?)^─", pane, re.M | re.S)
    return r.returncode == 0 and bool(boxes) and "".join(boxes[-1].rsplit("\n❯", 1)[-1].split()) == "".join(msg.split())

def crss_send(crss, run_notice, session, msg, timeout=5, no_bus_mirror=False, key=None, send_now=False):
    """True delivered; UNVERIFIED pasted and Enter pressed with no turn seen yet (never resend it); False for no session command, a missing tool, a refusal, a timeout or text still in the input box (a swallowed Enter)."""
    def verdict(r):
        if r.returncode == 0: return True
        if r.returncode == 1 and str(r.stdout or "").startswith("UNVERIFIED"):
            return False if box_holds(crss, run_notice, session, msg, timeout) else UNVERIFIED
        return False
    if not crss: return False
    env = {"env": {**os.environ, "CRSS_NO_BUS_MIRROR": "1", **({"CRSS_SEND_NOW": "1"} if send_now else {})}} if no_bus_mirror else ({"env": {**os.environ, "CRSS_SEND_NOW": "1"}} if send_now else {})
    argv = [crss, "send", session, msg]
    if key and _has_key(crss, run_notice):
        k = batch.clean_key(key)
        argv = [crss, "send", session, "--key", k, msg]
        try: r = run_notice(argv, strict=True, capture_output=True, text=True, timeout=timeout, **env)
        except (OSError, subprocess.TimeoutExpired): return False
        if r.returncode == 2 and re.search(r"(?i)unknown (option|flag)|unrecognized|invalid option|unexpected.*--key|--key.*(unknown|unrecognized)", (r.stderr or "") + (r.stdout or "")):
            _KEY_CACHE[crss] = False   # another program: one cached check, then send as before
            argv = [crss, "send", session, msg]
        else:
            return verdict(r)
    try: r = run_notice(argv, strict=True, capture_output=True, text=True, timeout=timeout, **env)
    except (OSError, subprocess.TimeoutExpired): return False
    return verdict(r)

def sent(target, rec):
    """True when every channel target needs is already marked in rec."""
    return not ((target.get("bus_to") and not rec.get("bus")) or (target.get("live_s") and not (rec.get("wake") or rec.get("gave_up")))) and bool(target.get("bus_to") or target.get("live_s"))

def post_message_id(res):
    if isinstance(res, dict): return str(res.get("message_id") or "")
    if mid := getattr(res, "message_id", ""): return str(mid)
    try: return str(json.loads(getattr(res, "stdout", "") or "").get("message_id") or "")
    except (TypeError, ValueError, AttributeError): return ""

def ack_bus(message_id, recipient, timeout=5):
    if not message_id or not recipient or not (bus := _config.site_path("bus")): return False
    try: return run_notice([sys.executable, str(bus), "ack", "--message-id", message_id, "--recipient", bus_recipient(recipient)], strict=True, cwd=bus.parents[1], capture_output=True, text=True, timeout=timeout).returncode == 0
    except Exception: return False

MAX_WAKE_TRIES = 3   # then stop waking and post the notice once to the owner mailbox
WAKE_TRIES = MAX_WAKE_TRIES

def _post_ok(res):
    return res.returncode == 0 if hasattr(res, "returncode") else bool(res)

def _wake_ok(res):
    return (res == "ok" or res == UNVERIFIED) if isinstance(res, str) else bool(res)

def _call_wake(wake, session, summary, key=None, no_bus_mirror=False, send_now=None):
    extra = {} if send_now is None else {"send_now": send_now}
    try: return wake(session, summary, key=key, no_bus_mirror=no_bus_mirror, **extra)
    except TypeError:
        try: return wake(session, summary, no_bus_mirror=no_bus_mirror, **extra)
        except TypeError: return wake(session, summary)

def _call_send(fn, to, msg, key=None, send_now=None, no_bus_mirror=False):
    extra = {} if send_now is None else {"send_now": send_now}
    try: return fn(to, msg, key=key, no_bus_mirror=no_bus_mirror, **extra)
    except TypeError:
        try: return fn(to, msg, no_bus_mirror=no_bus_mirror, **extra)
        except TypeError: return fn(to, msg)

def deliver(summary, key, targets, done, now, *, post, wake, sender="swarm", loud=False):
    """Send to each target, marking each channel so retries never repeat; wake attempts are capped, then mailed.
    A pane wake settles before the bus row is written, so the mailbox watcher never wakes the owner for a notice already on the pane;
    a wake that never reaches the owner leaves the row unread for the watcher."""
    ok = True
    for t in targets:
        before = ok
        rec = done.setdefault(t["who"], {})
        bus_to = t.get("bus_to")
        if t.get("live_s") and not rec.get("wake") and not rec.get("gave_up"):
            tries = int(rec.get("tries") or 0)
            if tries < MAX_WAKE_TRIES:
                no_mirror = bool(bus_to)   # deliver writes the bus row itself once the wake is settled
                res = _call_wake(wake, t["live_s"], summary, key=key, no_bus_mirror=no_mirror, send_now=True if loud else None)
                if _wake_ok(res):
                    rec["wake"] = True; rec.pop("tries", None)
                    if bus_to and not rec.get("bus"):
                        pres = post(summary, key, to=bus_to, sender=sender)
                        if not _post_ok(pres):
                            ok = False
                        else:
                            rec["bus"] = True; rec.update({"message_id": mid} if (mid := post_message_id(pres)) else {})
                    if rec.get("bus"):
                        ack_bus(rec.get("message_id", ""), bus_to or "")   # pasted or sent on the pane (UNVERIFIED included): the message is delivered once, not again by the mailbox watcher
                else:
                    rec["tries"] = tries + 1; ok = False
                    if rec["tries"] < MAX_WAKE_TRIES: continue
            if rec.get("tries", 0) >= MAX_WAKE_TRIES and not rec.get("wake"):
                if rec.get("bus"):
                    rec["gave_up"] = True; rec.pop("tries", None); ok = before   # bus already has the notice: no second post
                else:
                    res = post(summary, key, to=bus_to or t["who"], sender=sender)
                    if _post_ok(res):
                        rec["gave_up"] = True; rec.pop("tries", None); ok = before
                        if bus_to: rec["bus"] = True
                        rec.update({"message_id": mid} if (mid := post_message_id(res)) else {})
                    else: ok = False; continue
        if bus_to and not rec.get("bus") and not rec.get("gave_up"):
            res = post(summary, key, to=bus_to, sender=sender)
            if not _post_ok(res):
                ok = False; continue
            rec["bus"] = True; rec.update({"message_id": mid} if (mid := post_message_id(res)) else {})
            if rec.get("wake"): ack_bus(rec.get("message_id", ""), bus_to)   # bus-only rows stay unread for the mailbox watcher
        if rec.get("bus") or rec.get("wake") or rec.get("gave_up"): rec["at"] = now
    return ok

def seen_told(seen, tid, live_owner, live, resolve):
    """True when a job-end seen record (pushed.json) already delivered tid to live_owner's session."""
    rec = seen.get(tid) if isinstance(seen, dict) else None
    to = rec.get("to") if isinstance(rec, dict) else None
    if not isinstance(to, dict): return False
    for who, d in to.items():
        if isinstance(d, dict) and (d.get("wake") or d.get("bus")) and (who if who in live else resolve(who, live)) == live_owner: return True
    return False


# ---- READY-branch nudge: classification, staleness/cooldown and message formatting (moved from flat nudge.py) ----
OWNER = _config.site("owners")   # owner session -> the repos it lands
DESK = _config.site("desks")   # owner -> the session that reads its notices
FALLBACK = _config.site("fallback")   # takes branches of repos with no listed or live owner
BASE_OWNERS = set(_config.site("base_owners"))

BASE_GAP = 6 * 3600   # first gap between crss sends for one owner
SEND_AFTER = 24 * 3600   # a branch must have waited this long before it may wake an owner
FAIL_WINDOW = 6 * 3600   # a recent failure is urgent: it wakes its owner on this run, never batched into the digest


class NudgeCtx:
    """The old-module hooks the thin nudge.py wrapper injects; core/notify itself imports no flat root module."""
    def __init__(self, *, root, crss, now, rows_fn, status_rows_fn, row_stamp, brief_owner, resolve_recipient,
                 send_fn, held_fn, tested_prs_fn, is_automated, seen_file, base_of, pending_bases):
        self.root, self.crss, self.now = root, crss, now
        self.rows_fn, self.status_rows_fn, self.row_stamp = rows_fn, status_rows_fn, row_stamp
        self.brief_owner, self.resolve_recipient, self.send_fn = brief_owner, resolve_recipient, send_fn
        self.held_fn, self.tested_prs_fn, self.is_automated = held_fn, tested_prs_fn, is_automated
        self.seen_file, self.base_of, self.pending_bases = seen_file, base_of, pending_bases

def sig_of(branch, row, sha):
    """Branch + tip sha + verdicts: only a new commit or a new verdict refreshes the stored signature; counters and text do not."""
    verdict = "|".join(row[3:5]) if len(row) > 4 else ""
    return branch + "|" + sha + "|" + verdict if sha else branch + "|" + verdict

def last_sha(state):
    """Tip sha inside a stored signature, '' for the no-sha form (branch + two verdict fields)."""
    p = str(state).split("|")
    return p[1] if len(p) == 4 else ""

def only_sha_presence_differs(rec, new):
    """Sha found on one run and not the other, same verdicts: nothing changed. A sha other than the last one seen is a change."""
    old = str(rec.get("state"))
    a, b = last_sha(old), last_sha(new)
    if bool(a) == bool(b): return False
    bare = lambda s: "|".join(p for i, p in enumerate(s.split("|")) if i != 1 or not last_sha(s))
    return bare(old) == bare(new) and (not b or (rec.get("sha") or b) == b)

def parked_names(data):
    """Sessions whose crss state is parked, from the last crss ls --json records; a parked session is never woken."""
    out = set()
    if not isinstance(data, list): return out
    for x in data:
        if not isinstance(x, dict): continue
        if x.get("parked") is True: out.add(x.get("name")); continue
        if "park" in str(x.get("state") or x.get("status") or "").strip().lower(): out.add(x.get("name"))
    return out

def resolve_base(base, live):
    """Base owner name -> the live session that owns it now: live desk first, else exact, else prefix, newest MMDD first."""
    if (desk := DESK.get(base)) and desk in live: return desk
    if base in live: return base
    hits = [n for n in live if n and n.startswith(base + "-")]
    if not hits: return None
    def day(n):
        m = re.search(r"(\d{4})$", n.rsplit("-", 1)[-1])
        return int(m.group(1)) if m else 0
    return sorted(hits, key=lambda n: (day(n), n), reverse=True)[0]

def first_of(rec, now):
    """First time a branch was seen READY (falls back to the old at/now for migrated entries)."""
    return now if not isinstance(rec, dict) else rec.get("first") or rec.get("at") or now

def digest_path(root, owner):
    return pathlib.Path(root) / "DIGEST" / f"{owner}.md"

def write_digest(root, owner, waiting, ready, seen, now):
    """DIGEST/<owner>.md, overwritten each run, newest wait first, so the owner reads it on its next natural wake."""
    (pathlib.Path(root) / "DIGEST").mkdir(exist_ok=True)
    items = sorted(waiting, key=lambda b: (first_of(seen.get(b), now), b), reverse=True)
    out = [f"# READY swarm branches waiting for {owner}", f"_updated {time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime(now))}_", ""]
    for b in items:
        verdict = "|".join(ready[b][3:5]) if len(ready[b]) > 4 else ""
        out.append(f"- {b} ({verdict}) — waited {int((now - first_of(seen.get(b), now)) / 3600)}h")
    digest_path(root, owner).write_text("\n".join(out) + "\n")

def drop_digest(root, owner):
    try: digest_path(root, owner).unlink()
    except OSError: pass

def brief_text(root, tid):
    """The job's brief as filed, wherever it now lives; '' when it is gone."""
    return landing_state.brief_text(root, tid, dirs=("queue-merged", "done", "taken", "queue", "queue-parked"))

def job_repo(text):
    """Repo dir name a brief ran in, from its cwd; '' when the brief names none."""
    m = re.search(r"^cwd:[ \t]*(.+)$", text or "", re.M)
    return pathlib.Path(m[1].strip()).name if m else ""

def repo_owner_keys(xs):
    """Canonical basenames and real paths a site.owners entry covers (a repo may be listed by basename or path)."""
    out = set()
    for x in ([xs] if isinstance(xs, (str, os.PathLike)) else xs or []):
        s = os.path.expanduser(str(x))
        if s: out.add(os.path.basename(s.rstrip("/"))); out.add(os.path.realpath(s))
    return out

def owner_for_job(tid, text, brief_owner):
    """Repo owner a failed job belongs to: the brief's repo when listed, else its by:/source owner; '' when unknown."""
    if repo := job_repo(text):
        for owner, repos in OWNER.items():
            if repo in repo_owner_keys(repos): return owner
    o = brief_owner(tid, text)
    return "" if o in ("", "unknown") else o

def latest_by_job(rows):
    """{tid: latest STATUS row}: the last row a job wrote decides whether it is still a live failure."""
    out = {}
    for r in rows[-6000:]:
        if r.job_id != "-": out[r.job_id] = list(r.cells)
    return out

def recent_failures(now, latest, row_stamp):
    """{tid: STATUS row} for jobs whose LATEST row is a failure inside the window: those must wake their owner, not wait for the digest."""
    out = {}
    for tid, c in latest.items():
        if not c[3].startswith("fail"): continue
        ep, _, _ = row_stamp(c)
        if ep is not None and now - ep <= FAIL_WINDOW: out[tid] = c
    return out

def chain_alive(tid, latest, root, base_of, pending_bases):
    """True when a successor (-cont/-retry/-rq/-again/-r, digits included) is queued, taken or finished: the chain carries the work, so the base failure is not news."""
    base = base_of(tid)
    try:
        if base in pending_bases(): return True
    except Exception as exc: logging.getLogger(__name__).debug("pending bases failed: %s", type(exc).__name__)
    def carries(k): return k != tid and not tid.startswith(k) and base_of(k) == base
    if any(carries(k) for k in latest): return True
    return any(carries(s) for d in ("done", "queue-merged") for s in (p.stem for p in (pathlib.Path(root) / d).glob(base + "-*.md")))

def done_push_told(tid, live_owner, live, seen_file):
    """True when done_push's completion push already delivered this job to the same live session (its seen file, resolved session)."""
    try: f = seen_file()
    except (OSError, ValueError): return False
    return seen_told(notify_load(f, {}), tid, live_owner, live, resolve_base)

def repos_by_branch(root):
    """work/<id> dir -> (branch on HEAD, repo dir) once per run; READY branches live in these worktrees."""
    root = pathlib.Path(root)
    try: wts = sorted((root / "work").iterdir())
    except OSError: return {}, {}
    out, by_name = {}, {}
    for w in wts:
        if not w.is_dir(): continue
        rc, br = git(w, "rev-parse", "--abbrev-ref", "HEAD", timeout=60)
        if rc or not br: continue
        repo = str(w)
        rc2, common = git(w, "rev-parse", "--git-common-dir", timeout=60)
        if rc2 == 0:
            p = pathlib.Path(common)
            if not p.is_absolute(): p = (w / p).resolve()
            repo = str(p.parent)
        out.setdefault(br, (str(w), repo)); by_name.setdefault(pathlib.Path(repo).name, set()).add(repo)
    return out, by_name

def branch_sha(branch, repos, by_name, repo_name=""):
    if not (hit := repos.get(branch)):
        for repo in sorted(by_name.get(repo_name, ())):   # worktree reaped: the repo ref still names the tip
            rc, sha = git(repo, "rev-parse", "--verify", "-q", "refs/heads/" + branch + "^{commit}", timeout=60)
            if rc == 0 and sha: return sha
        return ""
    w, repo = hit
    rc, sha = git(repo, "rev-parse", "--verify", "-q", "refs/heads/" + branch + "^{commit}", timeout=60)
    if rc != 0 or not sha: rc, sha = git(w, "rev-parse", "HEAD", timeout=60)
    return sha if rc == 0 else ""

def wake_failures(live, parked, now, ctx):
    """A failed job wakes its live repo owner on this run, once per job; returns how many messages were delivered."""
    root = pathlib.Path(ctx.root)
    if not live or (root / "NO_NUDGE").exists(): return 0
    delivered = 0
    latest = latest_by_job(ctx.status_rows_fn())
    fails = recent_failures(now, latest, ctx.row_stamp)
    if not fails: return 0
    f = root / "nudged_fail.json"; woken = notify_load(f, {})
    if not isinstance(woken, dict): woken = {}
    tries = woken.pop("_tries", {}) if isinstance(woken.get("_tries"), dict) else {}
    by_owner = {}
    for tid, row in fails.items():
        if tid in woken or ctx.is_automated(tid) or chain_alive(tid, latest, root, ctx.base_of, ctx.pending_bases): continue
        text = brief_text(root, tid) or brief_text(root, _base(tid))
        script = failscript_note(root, tid, text, now)
        if script and failscript_quiet(root, script, now):
            print(f"nudge: failure {tid} routine script {script} (no wake)"); woken[tid] = now; continue
        owner = owner_for_job(tid, text, ctx.brief_owner)
        if owner not in OWNER: continue
        live_owner = resolve_base(owner, live) if owner in BASE_OWNERS else owner
        if (live_owner is None or live_owner not in live) and FALLBACK in live: live_owner = FALLBACK
        if live_owner is None or live_owner not in live or live_owner in parked: continue
        if done_push_told(tid, live_owner, live, ctx.seen_file): continue
        by_owner.setdefault(live_owner, []).append((tid, row, owner))
    for live_owner, items in by_owner.items():
        msg = "swarm failure: " + "; ".join(f"{tid} {row[3]} ({row[4] if len(row) > 4 else '-'})" for tid, row, _owner in items) + "; requeue or fix now"
        stamps = ",".join(str(ctx.row_stamp(row)[0] if ctx.row_stamp else "") for _tid, row, _owner in items)
        key = batch.safe_key("failure", ",".join(sorted(tid for tid, _r, _o in items)), stamps)
        n = int(tries.get(key) or 0)
        ok = False
        if n < MAX_WAKE_TRIES:
            ok = _wake_ok(_call_send(ctx.send_fn, live_owner, msg, key=key, send_now=True, no_bus_mirror=True))
            if not ok: tries[key] = n + 1
        if ok or (n >= MAX_WAKE_TRIES or tries.get(key, 0) >= MAX_WAKE_TRIES):
            if not ok:
                owner = items[0][2]
                ok = _post_ok(POST(msg, key, to=owner))
            if ok:
                delivered += 1
                tries.pop(key, None)
                for tid, _row, _owner in items:
                    woken[tid] = now; print(f"nudge: failure {tid} -> {live_owner} (at once)")
    out = {t: at for t, at in woken.items() if isinstance(at, (int, float)) and now - at <= FAIL_WINDOW}
    if tries: out["_tries"] = tries
    notify_save(f, out)
    return delivered

def nudge_main(ctx):
    """One nudge run: pause check, failure wake, then per-owner READY digests; returns how many messages were delivered."""
    root = pathlib.Path(ctx.root)
    if (root / "NO_NUDGE").exists():
        print("nudge: paused (NO_NUDGE)"); return 0
    live, data = crss_live(ctx.crss, ctx.resolve_recipient, timeout=120)
    if live is None:
        print("nudge: no session runner configured (set site.session_cli); no owner checked" if not ctx.crss else "nudge: session list unreadable; no owner checked")
        return 0
    parked, now = parked_names(data), ctx.now()
    sent_n = wake_failures(live, parked, now, ctx) or 0   # failures/decisions/money wake their owner (job end normally did it); only routine READY lines go to the digest
    seen_f, raw = root / "nudged.json", notify_load(root / "nudged.json", {})
    seen = {b: dict(v) if isinstance(v, dict) else {"at": v, "state": None} for b, v in (raw.items() if isinstance(raw, dict) else ((b, now) for b in raw))}
    own_f, owners = root / "nudge_owners.json", notify_load(root / "nudge_owners.json", {})
    if not isinstance(owners, dict): owners = {}
    rows, held = ctx.rows_fn(), ctx.held_fn()
    dropped = _history.dropped_branches(root)
    ready = {r[1]: r for r in rows if len(r) > 5 and r[5] == "READY" and r[0] not in held and r[1] not in dropped}
    repos, by_name = repos_by_branch(root)
    sig = {b: sig_of(b, r, branch_sha(b, repos, by_name, r[0])) for b, r in ready.items()}
    for b, (row, sha) in ctx.tested_prs_fn().items():
        if row[0] not in held: ready[b], sig[b] = row, sig_of(b, row, sha)
    own_keys = {owner: repo_owner_keys(repos) for owner, repos in OWNER.items()}
    mapped = {x for v in own_keys.values() for x in v}
    orphans = sorted({r[0] for r in ready.values()} - mapped)   # a repo with no owner here would wait for ever: the lander takes it
    for owner, owner_repos in [*own_keys.items(), *([(FALLBACK, set(orphans))] if orphans else [])]:
        waiting = [b for b, r in ready.items() if r[0] in owner_repos]
        st = owners.get(owner); st = dict(st) if isinstance(st, dict) else {}
        prev = set(st.get("branches") or [])
        if not waiting:
            drop_digest(root, owner); owners.pop(owner, None); continue
        for b in waiting:
            rec = seen.get(b)
            if rec is None: seen[b] = {"at": now, "first": now, "state": sig[b], "sha": last_sha(sig[b])}; continue
            if rec.get("state") is None or "\t" in str(rec.get("state")): rec["state"] = sig[b]
            rec.setdefault("first", rec.get("at") or now)
            # kept apart from the signature so sha A -> none -> sha B still refreshes; a real new sha/verdict updates the record
            rec["sha"] = last_sha(rec["state"]) or rec.get("sha", "")
            if rec["state"] != sig[b] and not only_sha_presence_differs(rec, sig[b]):
                rec["state"], rec["sha"] = sig[b], last_sha(sig[b])
        write_digest(root, owner, waiting, ready, seen, now)
        if prev and (prev - set(waiting)): st["gap"], st["unanswered"], st["branches"] = BASE_GAP, 0, list(waiting)
        live_owner = resolve_base(owner, live) if owner in BASE_OWNERS else owner
        if (live_owner is None or live_owner not in live) and FALLBACK in live: live_owner = FALLBACK
        waited = [b for b in waiting if now - first_of(seen.get(b), now) >= SEND_AFTER]
        gap, last = st.get("gap", BASE_GAP), st.get("last")
        reason = None
        if live_owner is None or live_owner not in live: reason = "not in the live session list"
        elif live_owner in DESK.values(): reason = "desk session; it passes up decisions"
        elif live_owner in parked: reason = "parked"
        elif not waited: reason = "no branch has waited 24 h yet"
        elif last is not None and now - last < gap: reason = f"within the {int(gap / 3600)}h gap"
        if reason: print(f"nudge: {owner} digest only ({reason})")
        else:
            msg = ("READY swarm branches for your repos, a land verdict each: " + ", ".join(waiting) + f". Full digest: swarm/DIGEST/{owner}.md. The merge train lands them (auto repos merge --no-ff on local main; product repos owner-PR on lane/<id>-train). Never hand-edit landed" + ".txt; "
                   "a deliberate close goes through swarm drop ID --why dup-of:<id>|landed:<sha>|superseded-by:<id>|carried-by:<id>|operator:<reason>|void:<reason>|rejected:<reason>, recorded in dropped.tsv.")
            key = batch.safe_key("nudge", owner, ",".join(f"{b}={sig.get(b, '')}" for b in sorted(waiting)))
            n = int(st.get("wake_tries") or 0)
            ok = False
            if n < MAX_WAKE_TRIES:
                ok = _wake_ok(_call_send(ctx.send_fn, live_owner, msg, key=key, no_bus_mirror=True))
                if not ok: st["wake_tries"] = n + 1
            if ok or (n >= MAX_WAKE_TRIES or st.get("wake_tries", 0) >= MAX_WAKE_TRIES):
                if not ok: ok = _post_ok(POST(msg, key, to=owner))
                if ok:
                    st.pop("wake_tries", None); sent_n += 1
                    st["last"], st["branches"] = now, list(waiting)
                    st["unanswered"] = int(st.get("unanswered") or 0) + 1
                    st["gap"] = BASE_GAP * (2 ** st["unanswered"])   # loops back off until the owner answers
                    for b in waiting:
                        seen[b]["at"], seen[b]["state"] = now, sig[b]
                        seen[b]["sha"] = last_sha(sig[b]) or seen[b].get("sha", "")
        owners[owner] = st
    notify_save(seen_f, {b: rec for b, rec in seen.items() if b in ready})
    notify_save(own_f, owners)
    return sent_n


# ---- completion push: delivery tracking, asker resolution and the job-end failure wake (moved from flat done_push.py) ----
# The CLI sets HOOKS to what this module may not import (landing's ready, campaign, nudge, ops_loop._landed_info, the runner's note
# and telemetry's db_path). ROOT, CRSS and POST are module globals so a patch reaches the running code.
HOOKS = {}   # {land_ready, campaign, nudge, history, landed_info, note, db_path}
BUS = _config.site_path("bus")   # the message-bus CLI; None posts nothing
CRSS = settings.session_cli()   # the session command; "" sends nothing
PEND = {}   # (root, mailbox) -> {tid: entry}: routine notices held back for the next urgent wake of the same asker

def post_command(summary, key, to, kind="report"):
    """Run site.notify_cmd with {to}, {kind}, {subject} and {text} filled in; without one the line goes to the log."""
    cmd = settings.get("site.notify_cmd")
    if not cmd:
        print(f"notice for {to}: {summary}", file=sys.stderr); return True
    values = {"to": to, "kind": kind, "subject": key, "text": summary}
    argv = [re.sub(r"\{(to|kind|subject|text)\}", lambda m: values[m[1]], str(a)) for a in cmd]
    try: return subprocess.run([os.path.expanduser(argv[0]), *argv[1:]], capture_output=True, text=True, timeout=CALL_TIMEOUT_S, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired): return False

def meta_evidence_args(sender):
    """The bus post flag marking a post as script-triggered by sender."""
    return ["--evidence-json", json.dumps([{"type": "meta", "value": {"name": sender, "trigger": "script"}}], separators=(",", ":"))]

def post_bus(summary, key, to="", sender=""):
    if not BUS: return post_command(summary, key, _config.successor(bus_recipient(to or _config.site("coordinator"))))
    to, sender = _config.successor(bus_recipient(to or _config.site("coordinator"))), _config.successor(sender or _config.site("status"))
    try:
        r = run_notice([sys.executable, str(BUS), "post", "--idempotency-key", key, "--sender", sender, "--recipient", to, "--kind", "report", "--summary", summary, *meta_evidence_args(sender)], strict=True, cwd=BUS.parents[1], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r if r.returncode == 0 else False

POST = lambda *a, **k: post_bus(*a, **k)
CALL_TIMEOUT_S = 5   # bus/crss calls never hold a slot or the ops tick for long
SEND_TIMEOUT_S = 90   # `crss send` waits up to 60 s for the paste lock, pastes, then watches 10 s: killed early it reads as unsent and is pasted again
SEEN_F = "pushed.json"
LOCK_F = "pushed.lock"
CATCHUP_S = 48 * 3600   # only recent completions: a first run must not replay the whole STATUS history onto the bus
DROP_CATCHUP_S = 2 * 3600   # drops were silent before 12-23 and lone reviews before 12-25: two days of old ones must not wake their askers
GOOD = ("ok", "no-change", "reviewed")
MAX_POSTS = 25   # per run/process tick: a backlog drains over ticks instead of one burst
BAD = ("rv", "unknown", "-", "")
AUTOMATED = frozenset("rv rv2 rvy split probe sec hunt gaps audit slim perf edge docs docs2 lint cover supply surge backlog fill feed groom rb rbb res resb land selfcheck".split()) | set(settings.get("site.automated_prefixes"))

def _base(tid):
    return _paths.CHAIN.sub("", tid or "")

def seen_file(root=None):
    return (root or ROOT) / SEEN_F

def is_automated(tid):
    return (_base(tid).split("-", 1)[0] or "").lower() in AUTOMATED


FAIL_SCRIPT_MIN = 3   # a script failing this often in 24 h is routine: nobody is woken to read it again
_FAIL_DAY = 86400.0


def script_of(text):
    """The script a job ran: its run:/check: command's script token, verb when the command names none, '' without a brief."""
    try: h, _ = _brief.parse_headers(text or "")
    except Exception: return ""
    for k in ("run", "check"):
        cmd = (h.get(k) or "").strip()
        if cmd:
            toks = cmd.split()
            hit = next((t for t in toks if "/" in t or t.endswith((".sh", ".py"))), toks[0] if toks else "")
            return pathlib.Path(hit).name or hit
    return ""


def _failnote_seen(root):
    f = pathlib.Path(root) / "failnote.json"
    try: data = json.loads(f.read_text()) if f.exists() else {}
    except ValueError: data = {}
    return f, data if isinstance(data, dict) else {}


def failscript_note(root, tid, text, now):
    """Record a failed job's script once a day, so repeats pile up and routine scripts go quiet."""
    script = script_of(text)
    if not script: return ""
    f, seen = _failnote_seen(root)
    if seen.get(tid) and now - seen[tid] <= _FAIL_DAY: return script
    seen[tid] = now
    f2 = pathlib.Path(root) / "failscript.json"
    try: counts = json.loads(f2.read_text()) if f2.exists() else {}
    except ValueError: counts = {}
    if not isinstance(counts, dict): counts = {}
    row = [t for t in (counts.get(script) or []) if now - t <= _FAIL_DAY] + [now]
    counts[script] = row[-50:]
    f2.write_text(json.dumps(counts))
    f.write_text(json.dumps({k: v for k, v in seen.items() if now - v <= _FAIL_DAY}))
    return script


def failscript_quiet(root, script, now):
    """True when this script's failures are routine: FAIL_SCRIPT_MIN of them inside 24 h."""
    if not script: return False
    try: counts = json.loads((pathlib.Path(root) / "failscript.json").read_text())
    except Exception: return False
    if not isinstance(counts, dict): return False
    ts = [t for t in (counts.get(script) or []) if now - t <= _FAIL_DAY]
    return len(ts) >= FAIL_SCRIPT_MIN


def _member_fail_quiet(mid, mi, now):
    """A failed campaign member whose script fails routinely: treated like an automated job."""
    if not mi or mi["verdict"] in GOOD: return False
    s = failscript_note(ROOT, mid, brief_text_of(mid) or brief_text_of(_base(mid)), now)
    return bool(s) and failscript_quiet(ROOT, s, now)

def recorded_of(tid, base):
    """This job's job_submitters rows (own id, then -cont/-retry base), ignoring rv's placeholder; the first that is a mailbox, else the first."""
    p, rows = HOOKS["db_path"](ROOT), []
    if p.exists():
        with contextlib.suppress(sqlite3.Error), contextlib.closing(task.connect(p, ro=True)) as con:
            for b in (tid, base):
                rows.append(con.execute("SELECT submitter FROM job_submitters WHERE id LIKE ? AND submitter!='rv' ORDER BY id DESC LIMIT 1", (f"{b}|%",)).fetchone())
    found = [r[0] for r in rows if r and r[0] not in ("rv", "unknown", "-")]
    return next((s for s in found if is_mailbox(s)), found[0] if found else None)

def brief_text_of(tid):
    """The job's brief as filed, wherever it now lives; '' when it is gone (the flat done_push name for brief_text)."""
    return brief_text(ROOT, tid)

def _text_of(tid, base):
    own = brief_text_of(tid)
    if base != tid:
        bt = brief_text_of(base)
        who = by_of(bt) or source_of(bt)
        if bt and who and who.lower() not in BAD: return bt
    return own

def asker_of(tid, base, failed=False, automated=None, text=None):
    """Who asked: notify: header (who to wake), by: header (dated session names map to their mailbox; -cont inherits base), recorded submitter, else source/repo owner."""
    automated = is_automated(tid) if automated is None else automated
    text = _text_of(tid, base) if text is None else text
    if (n := notify_of(text)):
        clean = _clean(n)
        got = resolve(clean, "", None, None) if mailboxes() is not None else None
        return got or clean
    rec = recorded_of(tid, base)
    if not by_of(text) and (waiter := on_done_who(ROOT, tid, base)): text = f"by: {waiter}\n" + text
    if automated:
        names = [_config.successor(n) for n in (rec, by_of(text)) if n]
        for n in names:
            if is_mailbox(m := mailbox_of(n)): return m
            if (c := _clean(n)) and c in live_sessions(): return c
        return next((c for n in names if (c := _clean(n)) not in BAD), None)
    if rec and (clean := _clean(rec)) not in BAD:
        names = mailboxes(); got = resolve(clean, "", None, None)
        if got or names is None: return got or clean   # recorded submitter (BUS_SENDER / queuer) wins when it is reachable (or the registry is unreadable)
    to = resolve(None, text, HOOKS["history"].brief_owner(tid, text), INTAKE_FALLBACK if failed else None)
    return None if not to or to in BAD else to

def submitter_of(tid, base, brief_text=""):
    """Session that queued this job: recorded row, else source: line, else id prefix (crss send; bus posts go through recipient_for)."""
    if found := recorded_of(tid, base): return found
    owner = HOOKS["history"].brief_owner(tid, brief_text or "")
    return None if owner == "unknown" else owner

def latest_rows():
    """{tid: latest STATUS row cells} for the completion push: the last row a job wrote."""
    return latest_by_job(HOOKS["history"].rows(HOOKS["history"].status_file(ROOT)))

def chain_pending(tid):
    """A later attempt of this job (-cont, -retry, -rq, any depth) is queued or running."""
    return any(p.stem != tid and _base(p.stem) == _base(tid) for d in ("queue", "taken") for p in (ROOT / d).glob("*.md"))

def pending_bases():
    out = set()
    for d in ("queue", "taken", "queue-parked"):
        try: out.update(_base(p.stem) for p in (ROOT / d).glob("*.md"))
        except OSError: pass
    return out

def send_crss(session, msg, no_bus_mirror=False, key=None, send_now=False):
    return crss_send(CRSS, run_notice, session, msg, timeout=SEND_TIMEOUT_S, no_bus_mirror=no_bus_mirror, key=key, send_now=send_now)

def live_match(name, live):
    if not name or not live: return None
    if name in live: return name
    try: return resolve_base(name, live)
    except Exception: return None

def _same_person(a, b):
    """Same person/mailbox, so a dropped job's own dropper is not woken by its completion."""
    return bool(a and b) and mailbox_of(a) == mailbox_of(b)

def _target(who, live):
    if not who or who in BAD: return None
    names = mailboxes(); m = mailbox_of(who, names) if names is not None else _config.successor(bus_recipient(who))
    bus_to = m if names is None or m in names else None
    clean = _clean(m if bus_to else who); live_s = (live_match(clean, live) or live_match(m, live)) if live else None
    if not live_s and live is None and clean and clean not in BAD: live_s = clean   # crss liveness unknown: try the queuing session, never a session known to be gone
    return {"who": m if bus_to else who, "bus_to": bus_to, "live_s": live_s} if (bus_to or live_s) else None

ONDONE_F = "ONDONE.json"

@contextlib.contextmanager
def _on_done(root):
    """ONDONE.json as a dict, read and written back under its own lock; an unchanged one is not written."""
    p = pathlib.Path(root) / ONDONE_F
    with open(p.with_name(ONDONE_F + ".lock"), "a+") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        d = notify_load(p, {})
        if not isinstance(d, dict): d = {}
        before = dict(d)
        yield d
        if d != before: notify_save(p, d, indent=1)

def mark_on_done(root, tid, who):
    """Remember a session blocked in `swarm wait --on-done` on tid, so its result wakes it."""
    with _on_done(root) as d: d[tid] = {"who": who, "at": time.time()}

def _same_job(k, tid, base): return k in (tid, base) or _base(k) == base

def on_done_who(root, tid, base=None):
    """The session waiting for this job or an earlier attempt of it, or None."""
    d, base = notify_load(pathlib.Path(root) / ONDONE_F, {}), _base(tid) if base is None else base
    return next((v.get("who") for k, v in d.items() if isinstance(v, dict) and _same_job(k, tid, base)), None) if isinstance(d, dict) else None

def on_done_waiting(root, tid, base=None): return bool(on_done_who(root, tid, base))

def drop_on_done(root, tid):
    base = _base(tid)
    if not on_done_waiting(root, tid, base): return
    with _on_done(root) as d:
        for k in [k for k in d if _same_job(k, tid, base)]: del d[k]

def waits_on(root, tid, base):
    """True when a queued/taken brief waits on this job via `after:` or a session waits via `swarm wait --on-done`."""
    if on_done_waiting(root, tid, base): return True
    tokens = set()
    root = pathlib.Path(root)
    for d in ("queue", "taken", "queue-parked"):
        for p in (root / d).glob("*.md"):
            try: text = p.read_text(errors="replace")
            except OSError: continue
            m = re.search(r"^after:[ \t]*(.+)$", text, re.M)
            for x in re.split(r"[,\s]+", m[1].strip()) if m else ():
                t = _base(x)
                if t:
                    tokens.add(t)
                    if t.startswith("split-"): tokens.add(t[len("split-"):])
    return bool(tokens & {_base(tid), base})

def _deliver(summary, key, targets, done, now, loud=None, sender="swarm"):
    """Send to each target person, marking each person/channel so retries never repeat a delivered message."""
    if loud is None: loud = bool(LOUD_RX.search(re.sub(r"(?i)\blog=\S*", "", summary or "")))
    return deliver(summary, key, targets, done, now, post=POST, wake=send_crss, sender=sender, loud=loud)

def _rv(base):
    out = []
    for p in ("rv", "rv2"):
        try: v = HOOKS["land_ready"].verdict(p, base, root=ROOT)
        except Exception: v = ""
        if v and v != "none": out.append(v)
    return ",".join(out)

def _already_landed(branch):
    try: return branch in HOOKS["land_ready"].landed_set(root=ROOT)
    except Exception: return False

def _line(base, info):
    parts = [f"{base} {info['verdict']}"]
    if info.get("lane"): parts.append(f"lane={info['lane']}")
    if info.get("branch"): parts.append(f"branch={info['branch']}" + (" already landed" if _already_landed(info["branch"]) else ""))
    if info.get("detail"): parts.append(info["detail"])
    if (rv := _rv(base)): parts.append(f"rv={rv}")
    if info.get("log"): parts.append(f"log={info['log']}")
    if base.startswith("refill-") and info["verdict"] == "ok":   # its asker hears of the check only now
        with contextlib.suppress(OSError):
            if m := re.search(r"(?m)^output: *(\S+)", brief_text_of(base)): parts.append(f"report={m[1]} (act on its NEXT: line)")
    for rv in dict.fromkeys((f"rv-{base}", f"rv2-{base}", base if base.startswith(("rv-", "rv2-", "rvb-")) else "")):
        if rv and (ROOT / "reports" / f"{rv}.md").exists(): parts.append(f"verdict=reports/{rv}.md")
    return " ".join(parts)

DROP_QUIET_PREFIXES = ("superseded-by:", "moved-to:", "dup-of:", "landed:", "carried-by:")

def _drop_quiet(cells, who):
    """A dropped job has nothing to read when its drop reason moved the work on, or the asker dropped it themself."""
    if not cells or len(cells) < 4 or cells[3] != "dropped": return False
    text = " ".join(str(c) for c in cells[4:])
    m = re.search(r"\bby=([\w.:-]+)", text)
    if m and who and _same_person(m[1], who): return True
    return len(cells) > 4 and bool(re.match(r"(?:superseded-by|moved-to|dup-of|landed|carried-by):", str(cells[4]).strip()))

def _drop_quiet_entry(entry):
    """Same test for a held notice tuple (tid, base, info, tgt, done, ended, rv, why)."""
    info = entry[2] if len(entry) > 2 else {}
    if info.get("verdict") != "dropped": return False
    why = entry[7] if len(entry) > 7 else ""
    tgt = entry[3] if len(entry) > 3 else None
    who = tgt.get("who") if isinstance(tgt, dict) else None
    m = re.search(r"\bby=([\w.:-]+)", why or "")
    if m and who and _same_person(m[1], who): return True
    return bool(re.match(r"(?:superseded-by|moved-to|dup-of|landed|carried-by):", (why or "").strip()))

def completion_push(ids=None, wait=True, background=False, flush=False, now=None):
    """Push one message per finished/failed/stuck job to each asker, per person."""
    if background:
        threading.Thread(target=lambda: _quiet(completion_push, ids, now), daemon=False).start()
        return "push scheduled"
    try: fd = open(ROOT / LOCK_F, "a+")
    except OSError: return _completion_push(ids, now)
    fd.close()
    try: fh = landing_state.hold_lock(ROOT / LOCK_F, wait=wait)
    except BlockingIOError: return "push busy, deferred to the next tick"
    try: return _completion_push(ids, now)
    finally: fcntl.flock(fh, fcntl.LOCK_UN); fh.close()

def _quiet(fn, ids, now):
    try: fn(ids, False, False, False, now)   # non-blocking: a busy lock defers to the next tick instead of piling up threads
    except Exception as e:
        try: HOOKS["note"]("-", ids[0] if ids else "-", "completion push failed", f"{type(e).__name__}: {e}"[:160])
        except Exception as exc: logging.getLogger(__name__).debug("completion failure note failed: %s", type(exc).__name__)

class _PushState:
    pass


class _CampaignCtx:
    pass


def _cp_load(ids, now):
    now = time.time() if now is None else now   # before the rows are read: a job that ends during this push counts as later
    rows = latest_rows()
    last = {_base(t): t for t in rows}   # the last attempt of a job posts its own line
    f, seen_all = seen_file(), notify_load(seen_file(), {})
    if not isinstance(seen_all, dict): seen_all = {}
    stale = [k for k in seen_all if rows and k not in rows and not k.startswith("campaign:")]   # rows left the STATUS window: never read again
    for k in stale: del seen_all[k]
    pending = pending_bases()
    try: live = crss_live()
    except Exception: live = None
    st = _PushState()
    st.now, st.ids, st.rows, st.last = now, ids, rows, last
    st.f, st.seen_all, st.stale, st.pending, st.live = f, seen_all, stale, pending, live
    st.posted, st.skipped, st.failed, st.deferred, st.chain_skipped = [], [], [], 0, False
    st.campaign_posted, st.waiting, st.held = set(), {}, {}   # held: job notices per asker, sent after the loop (routine ones together)
    st.campaign, st.landed_info, st.scan = HOOKS["campaign"], HOOKS["landed_info"], ()
    st.proc = set(ids) if ids else set(rows)
    return st


def _cp_save_seen(st): notify_save(st.f, st.seen_all, indent=1)


def _cp_drop_skip(st, base, text, automated):
    if automated: return True   # sweeps/fills/groom/rv nobody asked for stay silent
    reason = "missing by:" if not (by_of(text) or source_of(text)) else "no mailbox"
    st.skipped.append(f"{base} ({reason})"); return True


def _cp_replay_pending(st):
    for (r, mb), pend_items in list(PEND.items()):
        if r != ROOT: continue
        for tid, entry in list(pend_items.items()):
            if tid in st.proc: continue
            base = _base(tid)
            later = st.last.get(base, tid)
            if later != tid and st.rows[later][3] != "dropped": pend_items.pop(tid, None); continue
            if isinstance(st.seen_all.get(tid), dict): pend_items.pop(tid, None); continue
            try: batch.add(st.held, *entry)
            except Exception as exc: logging.getLogger(__name__).debug("pending batch add failed: %s", type(exc).__name__)


def _cp_prev_delivered(rec):
    return bool(rec.get("wake") or rec.get("gave_up") or (rec.get("bus") and not rec.get("tries")))   # bus with wake tries left is not delivered yet


def _cp_member_of(campaign, mem, j):
    o = getattr(campaign, "owner", lambda jj, _m: _base(jj))(j, set(mem))
    if o in mem: return o
    return next((m for m in mem if j == m or j.startswith(m + "-") or j.startswith("split-" + m) or j.startswith(m + "-s")), o)


def _cp_told(seen_all, t): return "to" in (seen_all.get(t) or {})   # a job already named alone (mark() records its delivery): the campaign does not name it again


def _cp_listed(ctx, who):
    """Jobs this notice still owes who: only the new ones when the last list reached them, the missed list plus the new ones when it did not."""
    if who in ctx.prev_to:
        if _cp_prev_delivered(ctx.prev_to[who]): return list(ctx.new)
        keep = set(ctx.retry_mem) | set(ctx.new); return [m for m in ctx.mem if m in keep]
    return list(ctx.new) or list(ctx.retry_mem)


def _cp_summary(ctx, listed):
    out = [f"campaign {ctx.cid} done: {len(ctx.mem)} job(s)" + (f", {len(listed)} new" if ctx.since else "")]
    out += [ctx.member_line[m] for m in listed[:18] if m in ctx.member_line]
    if len(listed) > 18: out.append(f"... and {len(listed) - 18} more: {', '.join(listed[18:])}")
    return "\n".join(out[:20])


def _cp_member_quiet(ctx, mid):
    mi, t = ctx.infos.get(mid), ctx.runs.get(mid, mid)
    if not mi or mi["verdict"] not in GOOD: return False
    cells = ctx.rows.get(t) or []
    if ctx.refill_camp and mi["verdict"] == "ok": return True
    return batch.quiet(mi["verdict"], _rv(_base(t)), " ".join(str(c) for c in cells[4:]))


def _cp_quiet_for(ctx, listed):
    return bool(listed) and all(_cp_member_quiet(ctx, m) for m in listed) and not ctx.waits


def _cp_refill_next(tid):
    """The report output path key and the report's NEXT: line for a refill job, or (None, None) when either is missing."""
    try: text = brief_text_of(tid) or brief_text_of(_base(tid))
    except OSError: text = ""
    m = re.search(r"(?m)^output: *(\S+)", text or "")
    if not m: return None, None
    try: body = pathlib.Path(m[1]).read_text(errors="replace")
    except OSError: return None, None
    nx = next((re.sub(r"^NEXT:\s*", "", l).strip() for l in body.splitlines() if l.startswith("NEXT:")), None)
    if nx is None: return None, None
    return "campaign:refill-next:" + m[1], nx


def _cp_campaign(st, tid, cells, base, cid, ep, info):
    rows, seen_all, now, posted = st.rows, st.seen_all, st.now, st.posted
    campaign = st.campaign
    nk = re.sub(r'(?i)^asks?[-_ #]*', '', (cid or '').strip()).lower() or cid
    refill_camp = (cid or "").lower().startswith("refill-") or nk.startswith("refill-")
    ck = f"campaign:{nk}"
    if nk in st.campaign_posted:
        if nk in posted: seen_all.setdefault(tid, {"at": now, "verdict": "campaign-done"}); st.chain_skipped = True
        return   # not delivered: left unmarked, so the retry still names it
    prev = seen_all.get(ck) if isinstance(seen_all.get(ck), dict) else next((v for k, v in seen_all.items() if isinstance(k, str) and k.startswith("campaign:") and re.sub(r"(?i)^asks?[-_ #]*", "", k[9:].strip()).lower() == nk and isinstance(v, dict)), {})
    since = (prev.get("at") or 0) - 60 if prev.get("verdict") in ("campaign-done", "campaign-part") else None   # rows are stamped to the minute; a part delivery still announced its list to the targets it reached
    prev_to = {k: dict(v) for k, v in prev["to"].items() if isinstance(v, dict)} if isinstance(prev.get("to"), dict) else {}
    if since and ep < since and all(_cp_prev_delivered(r) for r in prev_to.values()): return   # the campaign was announced after this job ended (a failed target still retries its missed list)
    if nk not in st.waiting:
        try: st.scan = st.scan or campaign.scan(ROOT); st.waiting[nk] = campaign.pending(cid, ROOT, *st.scan)   # read once per push: it took 113 s with a read per campaign
        except FileNotFoundError: st.skipped.append(tid); return
    if st.waiting[nk]: return   # wait for the last job of the campaign
    if len(posted) >= MAX_POSTS: st.deferred += 1; return
    try: mem = campaign.members(cid, ROOT, *st.scan)
    except FileNotFoundError: st.skipped.append(tid); return
    runs = {m: st.last.get(m, m) for m in mem}
    if miss := [m for m in mem if runs[m] not in rows]:   # old member rows age out of the 6000-row tail, not the ledger
        lastall = {_base(r.job_id): r for r in HOOKS["history"].rows(HOOKS["history"].status_file(ROOT)) if r.job_id != "-"}
        for m in miss:
            if r := lastall.get(m): runs[m] = r.job_id; rows[r.job_id] = list(r.cells)
    infos = {m: st.landed_info(t, rows[t]) for m, t in runs.items() if t in rows}
    prev_mem = set(prev.get("members") or ())
    prev_jobs = set(prev.get("jobs") or ())
    if not prev_mem and prev_jobs:
        prev_mem = {_cp_member_of(campaign, mem, j) for j in prev_jobs}
    prev_fin = set(prev.get("finals", prev_mem))
    cand = mem if not since else [m for m, t in runs.items()
        if m not in prev_mem or (infos.get(m) and (m not in prev_fin or (t not in prev_jobs and t not in seen_all and (HOOKS["history"].row_stamp(rows[t])[0] or 0) >= since)))]
    new = [m for m in cand if not _cp_told(seen_all, runs.get(m, m))]
    unsent_prev = [w for w, r in prev_to.items() if not _cp_prev_delivered(r)]
    retry_mem = [m for m in mem if m in prev_mem]
    if not new and not unsent_prev:
        seen_all.setdefault(tid, {"at": now, "verdict": "campaign-done"}); st.chain_skipped = True; return
    quiet = [m for m in new if _drop_quiet(rows.get(runs[m]),
                asker_of(m, m, failed=bool((infos.get(m) or {}).get("verdict") not in GOOD), automated=is_automated(m) or _member_fail_quiet(m, infos.get(m), now)))]
    same_next = {}
    if refill_camp and new and not unsent_prev:
        for m in new:
            mi = infos.get(m)
            key, nx = _cp_refill_next(runs.get(m, m)) if mi and mi["verdict"] == "ok" else (None, None)
            if not key or (seen_all.get(key) or {}).get("next") != nx: break
            same_next[m] = (key, nx)
    if new and len(same_next) == len(new) and not unsent_prev:
        for m, (key, nx) in same_next.items():
            seen_all[key] = {"at": now, "verdict": "refill-next-same", "next": nx}
            seen_all.setdefault(runs[m], {"at": now, "verdict": "campaign-done"})
        seen_all[ck] = {"at": now, "verdict": "campaign-done", "members": mem,
                        "finals": sorted(m for m in mem if infos.get(m))}
        st.chain_skipped = True; return
    if new and len(quiet) == len(new) and not unsent_prev:
        for m in quiet: seen_all.setdefault(runs[m], {"at": now, "verdict": "campaign-done"})
        seen_all[ck] = {"at": now, "verdict": "campaign-done", "members": mem,
                        "finals": sorted(m for m in mem if infos.get(m))}
        st.chain_skipped = True; return
    member_line, member_tgt, bad, any_fail = {}, {}, False, False
    for mid in dict.fromkeys([*new, *retry_mem] if unsent_prev else new):
        mc, mi = rows.get(runs[mid]) or {}, infos.get(mid)
        if mi:
            mb = "" if not mi.get("branch") or "no branch" in " ".join(mc[4:]) else f"lane/{runs.get(mid, mid)}-swarm"
            member_line[mid] = _line(mid, {**mi, "branch": mb})
        else: member_line[mid] = f"{mid} state={mc[3] if len(mc) > 3 else '?'}"
        auto, failed_m = is_automated(mid), bool(mi and mi["verdict"] not in GOOD)
        if failed_m:
            s_m = failscript_note(ROOT, mid, brief_text_of(mid) or brief_text_of(_base(mid)), now)
            if s_m and failscript_quiet(ROOT, s_m, now): auto = True
        any_fail = any_fail or failed_m
        bad = bad or bool(mi and not auto and failed_m)
        try: member_tgt[mid] = _target(asker_of(mid, mid, failed=failed_m, automated=auto), st.live)
        except FileNotFoundError: member_tgt[mid] = None
    loud_camp = bool(bad) or any(LOUD_CAMP_RX.search(re.sub(r"(?i)\blog=\S*", "", l)) for l in member_line.values())
    targets, seen_who = [], set()   # (who key in the seen record, target) per recipient
    for mid in new[:18]:
        tgt = member_tgt.get(mid)
        if tgt and tgt["who"] not in seen_who:
            seen_who.add(tgt["who"]); targets.append((tgt["who"], tgt))
    for who in unsent_prev:   # a target the last notice never reached is retried here, whatever it asks for now
        if who in seen_who: continue
        try: tgt = _target(who, st.live)
        except FileNotFoundError: tgt = None
        if not tgt:
            fwd = _config.successor(who)
            tgt = {"who": fwd, "bus_to": fwd, "live_s": None} if mailboxes() is None or is_mailbox(fwd) else {"who": fwd, "bus_to": None, "live_s": fwd}
        seen_who.add(who); targets.append((who, {**tgt, "who": who}))
    ctx = _CampaignCtx()
    ctx.rows, ctx.cid, ctx.mem, ctx.runs, ctx.infos = rows, cid, mem, runs, infos
    ctx.prev_to, ctx.since, ctx.new, ctx.retry_mem, ctx.member_line = prev_to, since, new, retry_mem, member_line
    waits = waits_on(ROOT, tid, base) or any(waits_on(ROOT, t, _base(t)) for t in runs.values() if t in rows)
    ctx.refill_camp, ctx.waits = refill_camp, waits
    if not targets and bad and mailboxes() is not None and is_mailbox(INTAKE_FALLBACK):
        targets.append((INTAKE_FALLBACK, {"who": INTAKE_FALLBACK, "bus_to": INTAKE_FALLBACK, "live_s": None}))
    if not targets: st.skipped.append(f"{tid} (no mailbox)"); return
    jobs = sorted(runs.values())
    stamp = max((HOOKS["history"].row_stamp(rows[t])[0] or 0 for t in jobs if t in rows), default=0)
    base_key = nk + "-" + hashlib.sha1((nk + "|" + ",".join(jobs)).encode()).hexdigest()[:16]
    record_done = {k: dict(v) for k, v in prev_to.items()}
    ok_all, attempted = True, False
    hold_s = float(settings.get("ops.campaign_hold_s") or 0)
    for who, tgt in targets:
        listed = _cp_listed(ctx, who)
        if not listed: continue
        prev_rec = prev_to.get(who) or {}
        if not loud_camp and prev_rec and (prev_rec.get("wake") or prev_rec.get("bus") or prev_rec.get("gave_up")) and prev_rec.get("at") and now - float(prev_rec["at"]) < hold_s:
            record_done[who] = dict(prev_rec)   # already told within the hold: the next notice carries the current totals
            continue
        if tgt.get("bus_to") and ((not any_fail and not waits) or _cp_quiet_for(ctx, listed)): tgt = {**tgt, "live_s": None}
        # one key per recipient: the bus keys a post by (sender, key) alone, so a shared key to a second recipient is refused as a conflict and its wake is never tried
        key = batch.safe_key("campaign", base_key + "-" + (tgt.get("bus_to") or who), stamp)
        td = {who: dict(prev_to[who])} if not new and who in prev_to else {}   # a pure retry of the same list keeps the channels already delivered; new content is sent fresh
        ok_all = _deliver(_cp_summary(ctx, listed), key, [tgt], td, now, loud_camp) and ok_all
        attempted = True
        record_done[who] = td.get(tgt["who"], td.get(who, {}))
    if not attempted: return
    if not ok_all:
        if any(r.get("bus") or r.get("wake") or r.get("gave_up") or r.get("tries") for r in record_done.values()):
            seen_all[ck] = {"at": now, "verdict": "campaign-part", "branch": "", "sha": "", "commits": "", "jobs": jobs, "to": record_done,
                            "members": mem, "finals": sorted(m for m in mem if infos.get(m))}; _cp_save_seen(st)
        st.campaign_posted.add(nk); st.failed.append(tid); return
    if refill_camp:
        for m in new:
            mi = infos.get(m)
            key, nx = _cp_refill_next(runs.get(m, m)) if mi and mi["verdict"] == "ok" else (None, None)
            if key: seen_all[key] = {"at": now, "verdict": "refill-next", "next": nx}
    seen_all[ck] = {"at": now, "verdict": "campaign-done", "branch": "", "sha": "", "commits": "", "to": record_done,
                    "members": mem, "finals": sorted(m for m in mem if infos.get(m))}
    for t in (tid, *(x for m, r in runs.items() if infos.get(m) for x in (m, r))): seen_all[t] = {"at": now, "verdict": "campaign-done"}   # one with no end row yet stays unmarked
    _cp_save_seen(st); st.campaign_posted.add(nk); posted.append(nk)


def _cp_job(st, tid, cells):
    rows, seen_all, now = st.rows, st.seen_all, st.now
    old = seen_all.get(tid)
    if old is not None and not (isinstance(old, dict) and isinstance(old.get("to"), dict)): return
    ep, _, _ = HOOKS["history"].row_stamp(cells)
    if ep is None or now - ep > (DROP_CATCHUP_S if cells[3] in ("dropped", "reviewed") or tid.startswith(("rv-", "rv2-")) else CATCHUP_S): return
    base, automated = _base(tid), is_automated(tid)
    try: text, cid = _text_of(tid, base), st.campaign.brief_campaign(tid, ROOT) or st.campaign.brief_campaign(base, ROOT)
    except FileNotFoundError: st.skipped.append(tid); return
    quiet_fail = False
    if cells[3].startswith("fail"):
        s = failscript_note(ROOT, tid, text or brief_text_of(tid) or brief_text_of(base), now)
        quiet_fail = bool(s) and failscript_quiet(ROOT, s, now) and not waits_on(ROOT, tid, base)
    if not cid and tid.startswith(("rv-", "rv2-")) and base.split("-", 1)[1] in st.last: return   # the build's own completion woke the asker; a review with no build is a job of its own
    if base in st.pending:
        if chain_pending(tid) and st.landed_info(tid, cells):
            seen_all[tid] = {"at": time.time(), "skipped": "retry-pending"}; st.chain_skipped = True
        return
    if (later := st.last.get(base, tid)) != tid and rows[later][3] != "dropped": return   # a later try posts its own line, unless it was dropped by hand
    info = st.landed_info(tid, cells)
    if not info: return
    nobr = not info.get("branch") or "no branch" in " ".join(cells[4:])
    log = cells[6] if len(cells) > 6 and cells[6] not in ("", "-") else ""
    info = {**info, "branch": "" if nobr else f"lane/{tid}-swarm", "log": info.get("log") or log}
    if cid:
        _cp_campaign(st, tid, cells, base, cid, ep, info)
        return
    if len(st.posted) >= MAX_POSTS: st.deferred += 1; return
    who = asker_of(tid, base, failed=info["verdict"] not in GOOD, automated=automated, text=text)
    if info["verdict"] == "dropped" and _drop_quiet(cells, who):
        seen_all[tid] = {"at": now, "verdict": "dropped"}; st.chain_skipped = True
        return
    tgt = _target(who, st.live) if who else None
    if not tgt: _cp_drop_skip(st, base, text, automated); return
    if info["verdict"] == "ok" and tgt["bus_to"] and not waits_on(ROOT, tid, base):
        tgt = {**tgt, "live_s": None}   # bus row only: mailbox-watch batches the wake
    done = old["to"] if isinstance(old, dict) and isinstance(old.get("to"), dict) else {}
    if sent(tgt, done.get(tgt["who"], {})): return
    if quiet_fail:
        seen_all[tid] = {"at": now, "verdict": "failscript-quiet"}; st.chain_skipped = True; return
    batch.add(st.held, tid, base, info, tgt, done, ep, _rv(base), " ".join(cells[4:]))


def _cp_mark(st, items, done):
    seen_all = st.seen_all
    for t, _b, i, *_ in items:
        seen_all[t] = {"at": time.time(), **{k: i[k] for k in ("verdict", "branch", "sha", "commits")}, "to": {k: dict(v) for k, v in done.items()}}
        drop_on_done(ROOT, t)
        for (r, mb), pend_items in list(PEND.items()):
            if r == ROOT: pend_items.pop(t, None)
    _cp_save_seen(st)


def _completion_push(ids=None, now=None):
    st = _cp_load(ids, now)
    _cp_replay_pending(st)
    for tid in st.ids or list(st.rows):
        cells = st.rows.get(tid)
        if not cells: continue
        _cp_job(st, tid, cells)
    st.deferred += batch.flush(ROOT, st.held, st.now, room=MAX_POSTS - len(st.posted), send=_deliver, mark=lambda items, done: _cp_mark(st, items, done), line=_line, mailbox_of=mailbox_of, by_of=by_of, posted=st.posted, failed=st.failed,
                            needs=lambda who, tids: any(waits_on(ROOT, t, _base(t)) for t in tids), pend=PEND,
                            quiet=lambda i: _drop_quiet_entry(i))
    if st.chain_skipped or st.stale: _cp_save_seen(st)
    nudge_mod = HOOKS["nudge"]
    if not notice_blocked([nudge_mod.CRSS], strict=True):   # job end: wake a failed job's repo owner now, not in 2 h
        try: nudge_mod.wake_failures(st.live, nudge_mod.parked_names(), st.now)
        except Exception as exc: logging.getLogger(__name__).debug("wake failures failed: %s", type(exc).__name__)
    return f"pushed {len(st.posted)}: {', '.join(sorted(st.posted))}" + (f"; no mailbox {', '.join(sorted(st.skipped))}" if st.skipped else "") + (f"; post failed, retry later {', '.join(sorted(st.failed))}" if st.failed else "") + (f"; {st.deferred} deferred to the next tick" if st.deferred else "")

def wait_rows(root, ids, place_of):
    """swarm wait --json: one object per job, keys id, state (final STATUS state, or queued/running/parked), lane, verdict ("" while unfinished)."""
    out = []
    for tid in ids:
        c, p = _history.final_row(root, tid), place_of(tid)
        lane = c[1] if c else ((_brief.parse_headers((root / p / f"{tid}.md").read_text(errors="replace"))[0].get("lane") if p else None) or "-")
        state = {"queue": "queued", "taken": "running", "queue-parked": "parked"}.get(p) or (c[3] if c else "unknown")
        out.append({"id": tid, "state": state, "lane": lane, "verdict": "" if p or not c else _history.report_outcome(c)})
    return out


def register_on_done(root, ids, who, place_of, resolve):
    """`swarm wait --on-done`: detach instead of blocking. ONDONE.json names the caller, and the completion push wakes it. The brief is
    never rewritten (a worker may be taking it), another asker is never replaced, and a wake that was not set is never claimed."""
    if not who:
        sys.exit("wait --on-done: no calling session (no session name from the environment or tmux); block with `swarm wait ID` instead")
    if not resolve(who, "", None, fallback=None):
        sys.exit(f"wait --on-done: asker {who!r} cannot be resolved (neither a registered mailbox nor a live session); block with `swarm wait {' '.join(ids)}` instead")
    def finished(tid):   # print its result line and exit like `swarm wait`
        c = _history.final_row(root, tid)
        if c:
            print("\t".join(c[:7]))
            raise SystemExit(0 if _history.report_outcome(c) == "ok" else 1)
        sys.exit(f"wait --on-done: no brief {tid} in queue, taken or queue-parked; nothing to wake you for")
    for tid in ids:
        place = place_of(tid)
        if not place: finished(tid)
        try: text = (pathlib.Path(root) / place / f"{tid}.md").read_text(errors="replace")
        except OSError: text = brief_text(root, tid)   # it moved on between the two reads
        existing = _history.by_value(text) or on_done_who(root, tid)
        if existing and bus_recipient(_history.owner_part(existing)) != bus_recipient(_history.owner_part(who)):
            sys.exit(f"wait --on-done: {tid} already names asker {existing}; not overwriting it — block with `swarm wait {tid}`")
        mark_on_done(root, tid, who)
        if not place_of(tid):   # it ended meanwhile, perhaps after its push
            drop_on_done(root, tid); finished(tid)
    handle = "on-done " + ",".join(ids)
    print(f"{handle}: done_push will wake you at completion (no polling) (asker {who})")
    return handle


def wait_jobs(root, ids, *, place_of, session_of, crss, timeout, as_json):
    """Block until every job in `ids` (and its -cont/-retry) left the queue; exit 0 ok, 1 failed, 2 on timeout.
    A `session: NAME` job that is running is waited for with `crss wait` first."""
    rc, local, sess, allids = 0, [], [], list(ids)
    for tid in ids:
        name = session_of(tid)
        if not name or place_of(tid) != "taken": local.append(tid); continue
        sess.append(tid)
        r = subprocess.run([crss, "wait", name, *(["--timeout", str(timeout)] if timeout else [])], stdout=sys.stderr if as_json else None)
        rc = max(rc, 2 if r.returncode == 1 else 0)
    ids = local
    if not ids and not sess: raise SystemExit(rc)
    watch = list(ids)
    if os.environ.get("SWARM_JOB"):   # a running job waits here: its children may start during a restart drain (claim.awaited_children)
        mark = pathlib.Path(root) / "live" / f"wait.{os.getpid()}"; mark.parent.mkdir(parents=True, exist_ok=True); mark.write_text("\n".join(ids) + "\n")
    t0, deadline = time.time(), (time.time() + timeout if timeout else None)
    while True:
        for t in list(watch):
            if not place_of(t):
                for suf in ("-cont", "-retry"):
                    c = t + suf
                    if place_of(c) and c not in watch: watch.append(c)
        if not any(place_of(t) for t in watch):
            break
        if deadline and time.time() > deadline:
            if as_json: print(json.dumps(wait_rows(root, allids, place_of)))
            else: print(f"wait: timeout after {int(time.time() - t0)} s still waiting for {', '.join(sorted({t for t in watch if place_of(t)}))}")
            raise SystemExit(2)
        time.sleep(5 if not deadline else min(5.0, max(0.2, deadline - time.time())))
    rows = _history.latest_rows_all(root)
    for tid in sess:
        for _ in range(8):
            if rows.get(tid) or not place_of(tid): break
            time.sleep(0.25); rows = _history.latest_rows_all(root)
    bad = []
    for tid in ids + sess:
        c = _history.final_row(root, tid)
        if c and not as_json: print("\t".join(c[:7]))
        if c and c[3] == "dropped": continue
        verdict = _history.report_outcome(c) if c else ""
        if tid in sess and not c: continue
        if verdict != "ok": bad.append(tid)
    if as_json: print(json.dumps(wait_rows(root, allids, place_of)))
    raise SystemExit(max(rc, 0 if not bad else 1))


def watch_command(watches, action, prefix, to, sender, as_json=False):
    """`swarm notify ls|add|rm` on the notify.json watches; returns the changed watches to save, else None."""
    d = watches
    def fail(msg):
        print(msg, file=sys.stderr); raise SystemExit(2)
    if action == "ls":
        if as_json: print(json.dumps({"watches": d["watch"]}))
        else:
            for w in d["watch"]: print(f"{w.get('prefix')} -> {w.get('to')} (sender {w.get('sender')})")
            if not d["watch"]: print("no watches")
        return None
    if not prefix: fail("notify: prefix required")
    if action == "rm":
        old = len(d["watch"]); d["watch"] = [w for w in d["watch"] if w.get("prefix") != prefix]
        if len(d["watch"]) == old: fail(f"notify: no watch for prefix {prefix!r}")
        if as_json: print(json.dumps({"state": "removed", "prefix": prefix}))
        else: print(f"removed watch {prefix}")
        return d
    to = _config.successor(to); d["watch"] = [w for w in d["watch"] if w.get("prefix") != prefix] + [{"prefix": prefix, "to": to, "sender": sender}]
    if as_json: print(json.dumps({"state": "watching", "prefix": prefix, "to": to, "sender": sender}))
    else: print(f"watch {prefix} -> {to} (sender {sender})")
    return d


# ---- who gets the bus line for a swarm job: a registered mailbox or a live crss session, never a made-up job-id prefix ----
REGISTRY = _config.site_path("mailbox_registry")
INTAKE_FALLBACK = _config.status_recipient()   # bounces, stuck jobs and failures with no match are still read here
SESSION_ENVS = ("BUS_SENDER", "CRSS_SESSION", "CRSS_SESSION_NAME")   # crss sets CRSS_SESSION for the session a command runs in
_cache = (None, None)
_live_cache = (0.0, None, None)

def wake_line(text=""):
    """The line `swarm add` prints: the queuing session completion push will wake, or why there is none."""
    who = asker(text); live = (live_sessions() or None) if who else None   # empty: crss ls failed or timed out, not "nobody is live"
    if who and live is None: live = live_sessions() or None   # one retry: a failed crss ls is not cached, so this asks again
    t = _target(who, live) if who else None
    if t and live is None: return f"the session list gave no answer; {t['live_s'] or _clean(who)} is tried when the job ends"
    if t and t.get("live_s"): return "you will be woken: " + t["live_s"]
    if not who or who in BAD:
        if not (_config.site_path("bus") or settings.session_cli()): return ""
        return "no wake: no asking session (no by:, BUS_SENDER or CRSS_SESSION)"
    return "no wake: " + f"{who} is not a live session"


_HOME = pwd.getpwuid(os.getuid()).pw_dir   # the account's real home: a test that moves HOME must not move the guard
_REAL_CRSS = _HOME + "/.local/bin/crss"
_BUS_CFG = str(_config.site_path("bus") or "")
_BUS_HOMES = [os.path.dirname(os.path.dirname(_BUS_CFG))] if _BUS_CFG else []   # any argument into the bus's home is the production bus
_BUS_NAMES = [os.path.basename(_BUS_CFG)] if _BUS_CFG else []
_REAL_RUN = subprocess.run


def in_test():
    """True inside pytest/unittest or a test_*.py script run directly."""
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"): return True
    return pathlib.Path(str((getattr(sys, "argv", None) or [""])[0])).name.startswith("test_")


def _prod_notice(args):
    if not args: return False
    exe = args[0]
    if exe == "crss" or exe == _REAL_CRSS or (pathlib.Path(exe).name == "crss" and pathlib.Path(exe).resolve() == pathlib.Path(_REAL_CRSS).resolve()):
        return True
    if any(h in a for a in args for h in _BUS_HOMES) or any(a.endswith("/bin/" + n) for a in args for n in _BUS_NAMES): return True
    return any("bin/" + n in args for n in _BUS_NAMES)


def notice_blocked(cmd, strict=False):
    """True when a test is about to invoke the production bus/crss (not a test fake; strict also blocks spy runners)."""
    if not in_test(): return False
    args = [str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else str(cmd).split()
    if not _prod_notice(args): return False
    return strict or subprocess.run is _REAL_RUN


def run_notice(cmd, strict=False, **kw):
    """subprocess.run for bus/crss notices: one guard keeps tests off the production transports; test fakes still run."""
    if notice_blocked(cmd, strict):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="blocked in test")
    return subprocess.run(cmd, **kw)


def mailboxes():
    """Mailbox and alias names (cached by mtime), or None when the registry cannot be read."""
    global _cache
    try:
        key = (str(REGISTRY), REGISTRY.stat().st_mtime_ns)
        if _cache[0] != key:
            d = notify_load(REGISTRY)
            if not isinstance(d, dict): raise ValueError("bad mailbox registry")
            _cache = (key, frozenset([m["mailbox"] for m in d["mailboxes"]] + list(d.get("aliases") or {})))
        return _cache[1]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def is_mailbox(name):
    return name in (mailboxes() or ())


def by_of(text):
    m = _history.BY_RE.search((text or "")[:400])
    return (m[1].rsplit(":", 1)[-1] or None) if m else None


def notify_of(text):
    """The brief's notify: header (who to wake), owner component; None when absent."""
    m = re.search(r"(?im)^notify\s*:\s*([\w.:-]+)", (text or "")[:400])
    return (m[1].rsplit(":", 1)[-1] or None) if m else None


def source_of(text):
    """The name on a brief's source:/submitter:/from:/by: line (first 400 characters), or None; by: tool:owner names the owner."""
    m = re.search(r"(?im)^(?:source|submitter|from|by)\s*:\s*([\w.:-]+)", (text or "")[:400])
    return (m[1].rsplit(":", 1)[-1] or None) if m else None


def asker(text="", env=None):
    """Who asked at intake: notify: then by: header, else BUS_SENDER, else the crss session env (dated names map to their mailbox)."""
    if (v := notify_of(text) or by_of(text)): return v
    env = os.environ if env is None else env
    for k in SESSION_ENVS:
        if (v := (env.get(k) or "").strip()): return v


def bus_recipient(name):
    """Strip site.session_prefix, even when the mailbox registry is unavailable."""
    return name.removeprefix(settings.get("site.session_prefix")) if isinstance(name, str) else name


def _clean(name):
    if not isinstance(name, str): return name
    return bus_recipient(name.rsplit(":", 1)[-1])


def live_sessions(ttl=30):
    """Live crss session names (without the session prefix, cached for ttl s), or frozenset() when crss ls is unavailable."""
    global _live_cache
    crss = CRSS
    if not crss: return frozenset()
    now = time.monotonic()
    if _live_cache[2] is not None and _live_cache[1] == crss and now < _live_cache[0]:
        return _live_cache[2]
    names, _ = crss_live(crss=crss, run_notice=run_notice, timeout=5)
    out = frozenset(_clean(n) for n in (names or ()) if isinstance(n, str) and n)
    _live_cache = (now + ttl, crss, out) if names is not None else (0.0, None, None)
    return out


def mailbox_of(name, names=None):
    """Map a dated session name (desk-1221) to its registered mailbox (desk); exact names win."""
    names = mailboxes() if names is None else names
    name = bus_recipient(name)
    name = _config.successor(name)
    if not name or not names or name in names: return name
    if (clean := _clean(name)) in names: return clean
    base = re.sub(r"(?:-\d{2,8})+$", "", clean)
    return next((c for c in (base, base.lower(), clean.lower()) if c in names), name)


def _repo_owner(text):
    """OWNER mailbox of the repo on the brief's cwd: line (a worktree maps to its main repo)."""
    if not (m := re.search(r"(?m)^cwd:[ \t]*(\S.*?)[ \t]*$", text or "")): return None
    cwd = m[1]
    if os.path.isdir(cwd):
        common = git_text(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip("/")
        if os.path.basename(common) == ".git": cwd = os.path.dirname(common)
    name = os.path.basename(os.path.realpath(cwd))
    for owner, repos in OWNER.items():
        if name in repo_owner_keys(repos):
            return (resolve_base(owner, live_sessions()) or owner) if owner in BASE_OWNERS else owner
    return ""


def resolve(recorded, text, today=None, fallback=INTAKE_FALLBACK):
    """First mailbox or live crss session of: recorded submitter, the brief's by:/source: line, the repo owner; else fallback.
    An unreadable registry returns `today`, the caller's old derivation."""
    recorded = _config.successor(_clean(recorded))
    today = _config.successor(_clean(today))
    names = mailboxes()
    if names is None: return today
    src = by_of(text) or source_of(text)
    live = None
    for cand in (recorded, src):
        if not cand: continue
        cand = _config.successor(_clean(cand))
        if (m := mailbox_of(cand, names)) in names: return _config.successor(m)
        if live is None: live = live_sessions()
        if (clean := _clean(cand)) and clean in live: return clean
    owner = _repo_owner(text)
    return owner if owner in names else fallback
