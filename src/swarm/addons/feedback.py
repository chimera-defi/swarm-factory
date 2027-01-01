"""Problems found, turned into briefs: the FEEDBACK.tsv intake (`swarm feedback`) and its walk, the failure-to-fix loop,
and the hamster lane's review briefs. Duties take the injected ``env``, like addons/operator.py."""
from __future__ import annotations
import sqlite3

import datetime, fcntl, hashlib, itertools, os, pathlib, re, statistics, subprocess, sys, time

from swarm.boxes.hamster import git
from swarm.core import brief as _brief, config, derived as _derived, history, secrets, settings, telemetry_parse as _tp, telemetry_views as _tv
from swarm.core import paths as _paths
from swarm.core.landing import proof
from swarm.core.paths import ROOT as _ROOT, id_name   # private: ops_loop forwards this module, and a public ROOT would shadow its own


# ---- intake file
TERMINAL = ("landed", "dropped")


def fb_path(root):
    return pathlib.Path(root) / "FEEDBACK.tsv"


class fb_lock:
    def __init__(self, root):
        self.fh = open(fb_path(root).with_suffix(".lock"), "a+")
    def __enter__(self):
        fcntl.flock(self.fh, fcntl.LOCK_EX); self.fh.seek(0); return self.fh
    def __exit__(self, *a):
        fcntl.flock(self.fh, fcntl.LOCK_UN); self.fh.close(); return False


def read_rows(root):
    try:
        text = fb_path(root).read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        f = line.split("\t")
        if len(f) >= 9:
            if len(f) > 11:
                f = f[:8] + ["\t".join(f[8:-2])] + f[-2:]
            r = (f[:11] + ["", ""])[:11]
            out.append(r)
    return out


def write_rows(root, rows):
    tmp = fb_path(root).with_suffix(".tmp")
    lines = []
    for r in rows:
        r = (list(r) + [""] * 11)[:11]
        while len(r) > 9 and r[-1] == "":
            r.pop()
        lines.append("\t".join(r) + "\n")
    tmp.write_text("".join(lines))
    tmp.replace(fb_path(root))


def fb_key(text):
    words = " ".join((text or "").lower().split())
    return hashlib.sha1(words.encode()).hexdigest()[:6]


def ts_now():
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())


def ts_epoch(text):
    try:
        return datetime.datetime.strptime(text or "", "%Y-%m-%dT%H:%MZ").replace(tzinfo=datetime.UTC).timestamp()
    except ValueError:
        return None


def scrub(text):
    return secrets.scrub(text)[:4000]


def fb_from():
    return (os.environ.get("CRSS_SESSION") or os.environ.get("USER") or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")


def fb_n(v):
    try:
        return int(v or 1)
    except (TypeError, ValueError):
        return 1


def fb_mailbox(name):
    if name and name not in (os.environ.get("CRSS_SESSION") or "", os.environ.get("USER") or "", "swarm-ops"):
        return name
    return config.role("swarm")


def fb_file(text, kind, name, root=_ROOT, ts=None):
    """Append or fold one note under fcntl.flock; returns (key, folded-into-key or "")."""
    text = scrub(text).replace("\t", " ").replace("\r", " ").replace("\n", " ")
    name = (name or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")
    key = fb_key(text)
    ts = ts or ts_now()
    with fb_lock(root):
        rows = read_rows(root)
        dup = next((r for r in rows if r[0] == key and r[4] not in TERMINAL), None)
        if dup:
            try:
                n = int(dup[7] or 1)
            except ValueError:
                n = 1
            dup[7] = str(n + 1)
            if name and name not in dup[2].split(", "):
                dup[2] = (dup[2] + ", " if dup[2] else "") + name
            write_rows(root, rows)
            return key, True
        rows.append([key, ts, name or fb_from(), kind, "new", "", "", "1", text])
        write_rows(root, rows)
        return key, False


def fb_open_rows(root):
    return [r for r in read_rows(root) if r[4] not in TERMINAL]


def _sha_on_main(repo, sha):
    """True when sha names a commit and is an ancestor of repo's main."""
    sha = (sha or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", sha):
        return False
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, "main"],
                          capture_output=True, stdin=subprocess.DEVNULL).returncode == 0


def fb_close_row(root, key, sha=None, stale_reason=None):
    """Close one open row: --sha proves it landed on main; --stale-reason drops it with the reason stored."""
    key = (key or "").removeprefix("fb-").strip()
    if not re.fullmatch(r"[0-9a-f]{6}", key):
        raise ValueError(f"bad key {key!r}")
    if bool(sha) == (stale_reason is not None):
        raise ValueError("pass exactly one of --sha SHA or --stale-reason TEXT")
    if sha:
        sha = sha.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{4,40}", sha):
            raise ValueError(f"bad sha {sha!r}")
        if not _sha_on_main(root, sha):
            raise ValueError(f"--sha {sha} is not an ancestor of main")
    else:
        stale_reason = scrub(stale_reason).replace("\t", " ").replace("\r", " ").replace("\n", " ").strip()
        if not stale_reason:
            raise ValueError("empty stale reason")
    with fb_lock(root):
        rows = read_rows(root)
        row = next((r for r in rows if r[0] == key and r[4] not in TERMINAL), None)
        if row is None:
            row = next((r for r in rows if r[0] == key), None)
        if row is None:
            raise KeyError(f"no row fb-{key}")
        if row[4] in TERMINAL:
            raise ValueError(f"fb-{key} already {row[4]}")
        if sha:
            row[4] = "landed"
            row[6] = row[6] or ts_now()
            row[10] = sha
        else:
            row[4] = "dropped"
            row[9] = stale_reason
        write_rows(root, rows)
        return row


def age_days(ts, now=None):
    ep = ts_epoch(ts)
    return None if ep is None else ((now or time.time()) - ep) / 86400.0


def feedback_line(root, now=None):
    """One `swarm status` line: 7d intake, landed and median days to land, open rows, oldest."""
    rows = read_rows(root)
    now = time.time() if now is None else now
    week = [r for r in rows if (age_days(r[1], now) or 999) <= 7]
    landed = [r for r in week if r[4] == "landed" and r[6]]
    days = [age_days(r[1], now) - age_days(r[6], now) for r in landed]
    med = statistics.median(days) if days else 0.0
    op = fb_open_rows(root)
    human = sum(1 for r in op if r[4] == "human")
    oldest = min(op, key=lambda r: ts_epoch(r[1]) or 0) if op else None
    tail = ""
    if oldest:
        ad = age_days(oldest[1], now) or 0
        tail = f"; oldest fb-{oldest[0]} {int(ad)}d"
    return (f"feedback 7d: {len(week)} in, {len(landed)} landed, median {med:.1f} days to land; "
            f"open {len(op)} ({human} human){tail}")


# ---- 6b swarm feedback intake (FEEDBACK.tsv)
def fb_stems(root, *, env):
    """Brief stems in live and parked queue directories, plus status job ids."""
    stems = set()
    dirs = ["queue", "taken", "done"]
    try:
        dirs += [d.name for d in root.iterdir() if d.is_dir() and not d.is_symlink() and (d.name.startswith("queue-") or d.name == "parked" or d.name.startswith("parked-"))]
    except OSError:
        pass
    for d in dirs:
        p = root / d
        if p.is_dir():
            stems |= {f.stem for f in p.glob("bf-fb*.md")}
    return stems | {r.job_id for r in history.rows(env.status_file(root)) if r.job_id.startswith("bf-fb")}


def fb_brief_keys(root, *, env):
    """{feedback key: newest brief stem} for bf-fb<key>-<MMDDHHMM>* briefs."""
    out, soon = {}, time.strftime("%m%d", time.gmtime(time.time() + 86400))
    for s in sorted((_paths.CHAIN.sub("", s) for s in env.fb_stems(root)), key=lambda s: (s[12:16] <= soon, s)):   # the id has no year: a later date than tomorrow is last year's
        if m := re.match(r"bf-fb([0-9a-f]{6})-", s): out[m.group(1)] = s
    return out


def fb_duty_clean_since(root, duty, ts, now=None, *, env):
    """True once duty logged a clean run after ts with no later failure."""
    try:
        lines = (root / "OPS_LOOP.log").read_text().splitlines()
    except OSError:
        return False
    try:
        row = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%MZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return False
    now = datetime.datetime.fromtimestamp(time.time() if now is None else now, datetime.timezone.utc)
    best = None
    for line in lines:
        c = line.split("\t")
        if len(c) < 3 or c[1] != duty:
            continue
        m = re.match(r"(\d{2})-(\d{2}) (\d{2}):(\d{2})Z$", c[0])
        if not m:
            continue
        mo, da, h, mi = (int(x) for x in m.groups())
        t = None
        for y in (row.year, row.year + 1):   # a run after a year wrap belongs to the next year
            try:
                cand = row.replace(year=y, month=mo, day=da, hour=h, minute=mi)
            except ValueError:
                continue
            if row < cand <= now + datetime.timedelta(minutes=2) and (t is None or cand > t):
                t = cand
        if t is None or (best is not None and t < best[0]):
            continue   # a later line in the same minute wins, so an ERROR after a clean run is not masked
        best = (t, c[2])
    if best is None:
        return False
    return not best[1].startswith(("ERROR", "quarantined"))


def fb_pick_rows(root, briefs, now=None, *, env):
    """New bug rows ready to draft: n>=2 at once, n=1 once older than 6h and still open.

    A row whose source is an auto-filed duty failure is only ready when the same duty
    has not since run clean; the cap is 10, oldest first."""
    now = time.time() if now is None else now
    out = []
    for r in env.fb.read_rows(root):
        if r[4] != "new" or r[3] != "bug" or r[0] in briefs:
            continue
        n = env.fb.fb_n(r[7])
        if n >= 2:
            out.append(r)
            continue
        if n != 1:
            continue
        age = env.fb.age_days(r[1], now) or 0.0
        if age <= 6 / 24.0:
            continue
        m = re.match(r"ops_loop duty (\w+) failed", r[8] or "")
        if r[2] == "swarm-ops" and m and env.fb_duty_clean_since(root, m.group(1), r[1]):
            continue
        out.append(r)
    return sorted(out, key=lambda r: r[1])[:10]


def fb_set(root, key, status=None, brief=None, landed_ts=None, reason=None, merge_sha=None, *, env):
    if env.DRY: return
    with env.fb.fb_lock(root):
        rows = env.fb.read_rows(root)
        for r in rows:
            if r[0] == key and r[4] not in TERMINAL:
                if status is not None: r[4] = status
                if brief is not None: r[5] = brief
                if landed_ts is not None: r[6] = landed_ts
                if reason is not None: r[9] = reason
                if merge_sha is not None: r[10] = merge_sha
        env.fb.write_rows(root, rows)


def fb_landed(root, stem, *, env):
    """(ok, merge_sha): the row's brief branch is merged into main in the repo its brief names."""
    if not stem: return False, ""
    brief = next((p for d in ("done", "taken", "queue") if (p := root / d / f"{stem}.md").is_file()), None)
    if brief is None: return False, ""
    cwd = env.sw.header(env.read(brief))[0].get("cwd")
    branch = f"lane/{stem}-swarm"
    branch = (env.lp.lane_ref(cwd, branch) or branch) if cwd else branch
    if not cwd or env.run("git", "-C", str(cwd), "merge-base", "--is-ancestor", branch, "main")[0] != 0:
        return False, ""
    sha = env.git(cwd, "log", "main", "--merges", "-1", "--format=%H", f"--grep={stem}")
    if not sha:
        sha = env.git(cwd, "rev-parse", "--verify", "-q", branch) or env.git(cwd, "rev-parse", "main")
    return bool(sha), sha


def _brief_repo(root, stem):
    """The repo a brief names, from the first done/taken/queue copy, else None."""
    brief = next((p for d in ("done", "taken", "queue") if (p := pathlib.Path(root) / d / f"{stem}.md").is_file()), None)
    if brief is None: return None
    cwd = _brief.parse_headers(brief.read_text())[0].get("cwd")
    return pathlib.Path(cwd) if cwd else None


def _landing_sha(repo, stem):
    """The merge sha of lane/<stem>-swarm when it is on repo's main, else ''."""
    branch = proof.lane_ref(str(repo), f"lane/{stem}-swarm") or f"lane/{stem}-swarm"
    pat = f"^Merge lane/{re.escape(stem)}-swarm"
    sha = subprocess.run(["git", "-C", str(repo), "log", "main", "--merges", "-1", "--format=%H", f"--grep={pat}"],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
    if sha and _sha_on_main(repo, sha):
        return sha
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", branch, "main"],
                      capture_output=True, stdin=subprocess.DEVNULL).returncode != 0:
        return ""
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", branch],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
    return sha if _sha_on_main(repo, sha) else ""


def fb_repair_landed(root, *, apply=False):
    """Landed rows whose sha is not on main: re-point at the brief's on-main merge, else drop with the reason.

    Dry unless apply; returns [(key, action, detail)] for every row it reports or changes."""
    rows = read_rows(root)
    out = []
    for r in rows:
        if r[4] != "landed": continue
        sha = (r[10] or "").strip()
        stem = (r[5] or "").strip()
        if not sha and re.fullmatch(r"[0-9a-fA-F]{4,40}", stem):   # legacy rows cite the sha in the brief column
            if _sha_on_main(root, stem):
                r[10] = stem
                out.append((r[0], "repointed", stem))
                continue
            sha, stem = stem, ""
        if not stem and re.fullmatch(r"bf-[\w.-]+", sha): stem = sha
        repo = _brief_repo(root, stem) if stem else None
        if _sha_on_main(repo if repo and repo.exists() else root, sha): continue
        fixed = _landing_sha(repo, stem) if repo else (_landing_sha(root, stem) if stem else "")
        if fixed:
            r[10] = fixed
            out.append((r[0], "repointed", fixed))
        else:
            r[4] = "dropped"
            r[9] = f"landed sha {sha or '-'} is not on main and no on-main merge names {stem or 'the row'}"
            out.append((r[0], "dropped", r[9]))
    if apply and out: write_rows(root, rows)
    return out


def _fb_watch(root, key, to, env):
    if env.DRY: return
    f = root / "notify.json"; cfg = env.jload(f, {})
    ws, pref = cfg.get("watch") or [], f"bf-fb{key}"
    if to is None:
        new = [w for w in ws if w.get("prefix") != pref]
        if len(new) == len(ws): return
    else:
        if any(w.get("prefix") == pref for w in ws): return
        new = [*ws, {"prefix": pref, "to": to}]
    cfg["watch"] = new; env.jsave(f, cfg)


def fb_watch_add(root, key, to, *, env):
    _fb_watch(root, key, to, env)


def fb_watch_drop(root, key, *, env):
    _fb_watch(root, key, None, env)


def fb_human_post(key, text, *, env):
    """One message per feedback row key to the coordinator's mailbox (bus idempotency key per key)."""
    if getattr(env, "DRY", False): return False
    to = config.role("coordinator")
    if not to: return False
    return bool(env.recipient.post_bus(text, f"fb-human-{key}", to=to, sender="swarm-feedback"))


def fb_draft_text(listing, *, env):
    return (f"cwd: {env.ROOT}\nlane: {settings.effective_lane(settings.get("feedback.lane"))}\nRead {listing}: swarm feedback rows. Group near-duplicates; for each key that is bounded code work "
            f"(under 20 min) in a repo you can find under {env.WS} or {env.ROOT}, write {env.DRAFTS}/fb-<key>.md: line 1 'cwd: <absolute repo path>', line 2 'lane: any', "
            "then under 1200 bytes: the one change, the real end-to-end check command (run it once to see that it exists), and 'Last line: REPORT: sha, check, result'. "
            "Skip rows already fixed, needing a person, or only docs/review/cleanup; list unclear or non-code keys as human: <key> <reason>.\n"
            "Last line: REPORT: ids written, ids skipped and why.\n")


def feedback(st, *, env):
    """Walk FEEDBACK.tsv rows new -> drafting -> briefed -> landed | human | dropped."""
    root = env.ROOT
    read = env.read
    DRAFTS = env.DRAFTS
    fb = env.fb
    briefed_now = landed_now = human_now = drafting_now = 0
    status = history.raw_cells(env.status_file(root))
    fail_keys, drop_keys = set(), set()
    all_briefs = env.fb_brief_keys(root)
    for c in status:   # only the newest brief of a key speaks for it: an older dropped one does not hold its successor
        if len(c) > 3 and (m := re.match(r"bf-fb([0-9a-f]{6})-", c[2] or "")) and _paths.CHAIN.sub("", c[2]) == all_briefs.get(m.group(1)):
            if c[3] == "dropped":
                drop_keys.add(m.group(1))
            elif (c[3].startswith("fail") and not re.search(r"rc=-(9|15)\b", c[3])) or c[3] == "bad brief":
                fail_keys.add(m.group(1))
    briefs = {k: s for k, s in all_briefs.items() if k not in fail_keys | drop_keys}
    # fb drafts the drafting job wrote: lint and queue as bf-fb<key>-MMDDHHMM (intake() does this first in backfill)
    for f in sorted(DRAFTS.glob("fb-*.md")):
        try:
            young = time.time() - f.stat().st_mtime < 120
        except OSError:
            continue
        if young: continue
        key = f.stem[3:] if f.stem.startswith("fb-") else ""
        if not re.fullmatch(r"[0-9a-f]{6}", key) or key in briefs: continue
        text = read(f).rstrip() + "\n" + env.QUALITY
        bid = f"bf-fb{key}-{time.strftime('%m%d%H%M')}"
        ok = env.swarm("lint-brief", str(f))[0] == 0 and not env.GATED.search(text.split("\n", 2)[-1].replace(env.QUALITY, ""))
        if ok:
            if not env.DRY:
                (root / "queue").mkdir(exist_ok=True)
                (root / "queue" / f"{bid}.md").write_text(text.encode()[:2000].decode("utf-8", "ignore"))
                to = DRAFTS / "queued"; to.mkdir(exist_ok=True); f.rename(to / f.name)
            briefs[key] = bid
    # (1) new bug rows, loudest and oldest first, one draft job
    pick = env.fb_pick_rows(root, briefs)
    if pick and not env.draft_slot():
        name = "draft-rows-fb-" + time.strftime("%m%d%H%M")
        listing = DRAFTS / f"rows-{name}.md"
        if not env.DRY:
            DRAFTS.mkdir(parents=True, exist_ok=True)
            listing.write_text("\n\n".join(f"{r[0]}: {r[8]}\nkind: {r[3]} from {r[2]} n={r[7]}" for r in pick))
        if env.add_brief(name, env.fb_draft_text(listing)):
            for r in pick:
                env.fb_set(root, r[0], status="drafting")
            drafting_now = len(pick)
    # (4) the drafting job's human list, and keys it never drafted
    final = {c[2] for c in status if len(c) > 3 and c[2].startswith("draft-rows-fb-") and (c[3] == "ok" or c[3].startswith("fail") or c[3] == "dropped")}
    humans = {}
    alarm_rows = {r[0] for r in env.fb.read_rows(root) if "swarm-ops" in r[2].split(", ") and r[3] == "bug" and re.fullmatch(r"[a-z0-9_]+ (?:swarm|host|lane|self|provider|restart)", r[8] or "")}
    for stem in final:
        log = "\n".join(_tp.oc2_plain(read(p)) for p in sorted((root / "out").glob(f"{stem}.*.log")) if not p.name.endswith(".box.log"))   # on whatever lane it ran
        for m in re.finditer(r"human:\s*([0-9a-f]{6})\b([^\n]*)", log):
            if m.group(1) not in alarm_rows: humans.setdefault(m.group(1), m.group(2).strip()[:80])
        listed = read(DRAFTS / f"rows-{stem}.md")
        for m in re.finditer(r"([0-9a-f]{6}): ", listed):
            k = m.group(1)
            if k not in humans and k not in alarm_rows and not any((DRAFTS / d / f"fb-{k}.md").exists() for d in (".", "queued", "rejected")):
                humans.setdefault(k, "unclear or non-code")
    # (2)-(5) single pass over rows:
    # (2) queued/taken/done brief stems back to keys
    # (3) landed briefs: only this brief's own branch, proven in git/STATUS
    # (5) human rows post one coordinator-mailbox message; stale open rows are flagged
    landed_toks = set(read(env.landed_file(root)).split())
    new_n = folded = stale = 0
    def mark(r, status, **kw):
        env.fb_set(root, r[0], status=status, **kw)
        if not env.DRY: r[4] = status
    for r in fb.read_rows(root):
        key = r[0]
        stem = briefs.get(key)
        if stem and r[4] in ("new", "drafting"):
            mark(r, "briefed", brief=stem)
            briefed_now += 1
            who = fb.fb_mailbox(r[2].split(", ")[0])
            if who: env.fb_watch_add(root, key, env.recipient.resolve(who, "", who))
        if r[4] == "briefed":
            lstem = stem or all_briefs.get(key, "")
            branch = f"lane/{lstem}-swarm" if lstem else ""
            if (branch and branch in landed_toks) or env.said_done(f"bf-fb{key}"):
                merged, merge_sha = env.fb_landed(root, lstem)
                if merged:
                    mark(r, "landed", landed_ts=fb.ts_now(), merge_sha=merge_sha)
                    env.fb_watch_drop(root, key)
                    if not env.DRY:   # tell the submitter once (idempotency key per row)
                        who = fb.fb_mailbox(r[2].split(", ")[0])
                        if who and (to := env.recipient.resolve(who, "", who)):
                            env.recipient.post_bus(f"fb-{key} landed in {str(merge_sha)[:12]}: {r[8][:80]}", f"fb-reply-{key}",
                                                    to=to, sender="swarm-feedback")
                    landed_now += 1
            elif key in drop_keys:
                mark(r, "dropped"); env.fb_watch_drop(root, key)
            elif key in fail_keys:
                retry = st.setdefault("fb_retry", {})
                if retry.get(key):
                    mark(r, "human"); human_now += 1
                else:
                    retry[key] = 1; mark(r, "new")
        human_just = False
        if key in humans and r[4] in ("drafting", "new", "briefed"):
            mark(r, "human"); human_now += 1
            fb_human_post(key, f"swarm feedback {key} human: {humans[key]}", env=env); human_just = True
        if r[4] == "human" and not human_just:
            fb_human_post(key, f"swarm feedback {key} human: {r[8][:60]}", env=env)
        elif r[4] == "new":
            new_n += 1
        if r[4] not in fb.TERMINAL:
            ad = fb.age_days(r[1]) or 0
            if ad > 7:
                env.flag(st, f"swarm feedback {key} open {int(ad)}d")
                stale += 1
            if int(r[7] or 1) > 1:
                folded += 1
    return (f"in {new_n} folded {folded} drafting {drafting_now} briefed {briefed_now} "
            f"landed {landed_now} human {human_now} stale {stale}")


# ---- 9b failures digest + failure-to-fix loop: one brief per repeated fix-swarm cause, closed against its 24 h count
FIXF_MAX_NEW = 3
FIXF_NEEDLES = {
    "job_timeout": ("rc=124", 'return "timeout"', "timeout"), "noop": ("noop", "no-change"),
    "killed_sigterm": ("rc=-15", "SIGTERM", "on_term"), "crash": ("fail rc=", "crashed"),
    "tool_error": ("rc=2", "rc=127", "returncode"), "key_in_diff": ("key-in-diff", "key_leaked"),
    "sandbox_error": ("sandbox error", "sandbox failed", "sandbox_run"),
}

def _fixf_iso(now, hours, *, env): return env.insight_since(now, hours)

def _fixf_groups(tm, now, hours=24, *, env):
    """({fix-swarm cause: {count, lanes, examples}}, {brief cause: {count, lanes}}) from failures in the window."""
    db = env.telemetry_file(env.ROOT)
    if not db.exists(): return {}, {}
    try:
        con = tm.connect(ro=True)
        try:
            rows = con.execute("SELECT job, lane, ts, cause, blame, brief_id, detail FROM failures "
                               "WHERE ts >= ? AND blame != 'restart' ORDER BY ts DESC, rowid DESC", (env._fixf_iso(now, hours),)).fetchall()
        finally: con.close()
    except Exception:
        return {}, {}
    fix, brief = {}, {}
    for job, lane, ts, cause, blame, bid, detail in rows:
        if cause == "noop" and env.routing.noop_expected(bid or job): continue
        cls = tm.FIX_CLASS.get(blame, "fix-swarm")
        if cls == "fix-swarm":
            d = fix.setdefault(cause, {"count": 0, "lanes": {}, "examples": []})
            d["count"] += 1; d["lanes"][lane] = d["lanes"].get(lane, 0) + 1
            d["examples"].append({"ts": ts, "job": job, "lane": lane, "brief_id": bid or job, "detail": detail or ""})
        elif blame == "brief":
            d = brief.setdefault(cause, {"count": 0, "lanes": {}})
            d["count"] += 1; d["lanes"][lane] = d["lanes"].get(lane, 0) + 1
    return fix, brief

def _fixf_log_lines(job, lane, bid="", *, env):
    names = dict.fromkeys(n for stem in (job, bid) if stem for n in (f"{stem}.{lane}.log", f"{stem}.log"))
    for n in names:
        try: text = _tp.oc2_plain((env.ROOT / "out" / n).read_text(errors="replace"))
        except OSError: continue
        return text.splitlines()[-15:]
    return []

def _fixf_code_paths(cause, *, env):
    """Grep the cause in the box modules and the core owner modules (literal cause first, then mapped/word hints); file:line: text rows."""
    code = pathlib.Path(env.CODE).resolve()
    names = ("src/swarm/core/brief.py", "src/swarm/core/claim.py", "src/swarm/core/execute.py", "src/swarm/core/pools.py", "src/swarm/core/runner.py", "src/swarm/core/worker.py", "src/swarm/boxes/offload.py", "src/swarm/boxes/agent37.py")
    files, seen_p = [], set()
    for base in (env.ROOT, code):
        for n in names:
            p = base / n
            if p.exists() and (rp := p.resolve()) not in seen_p:
                seen_p.add(rp); files.append(p)
    low = cause.lower()
    tiers = [[low], [low.replace("_", "-"), low.replace("_", " ")], list(env.FIXF_NEEDLES.get(low, ())),
             [t for t in re.split(r"[^a-z0-9]+", low) if len(t) >= 4]]
    hits, seen = [], set()
    contents = []
    for p in files:
        try: contents.append((p, p.read_text(errors="replace").splitlines()))
        except OSError: pass
    for tier, needles in enumerate(tiers):
        for needle in needles:
            if not needle: continue
            for fi, (p, lines) in enumerate(contents):
                for i, line in enumerate(lines, 1):
                    if needle in line.lower():
                        label = f"{p.name}:{i}: {line.strip()[:180]}"
                        if label not in seen:
                            seen.add(label); hits.append((tier, fi, i, label))
        if hits: break
    return [h[3] for h in sorted(hits)[:10]]

def _fixf_item_id(cause, now, *, env): return f"fixf-{cause}-{time.strftime('%Y%m%d', time.gmtime(now))}"

def _fixf_re(cause, *, env): return re.compile(rf"^fixf-{re.escape(cause)}-\d{{8}}(?:-(?:cont|retry\d*|r\d+|rq))*$")

def _fixf_has(cause, dirs, cutoff, env):
    rx = env._fixf_re(cause)
    for d in dirs:
        p = env.ROOT / d
        if not p.is_dir(): continue
        for f in p.glob("fixf-*.md"):
            if not rx.match(f.stem): continue
            if cutoff is None or d != "done": return True
            try:
                if f.stat().st_mtime >= cutoff: return True
            except OSError: pass
    return False

def _fixf_open(cause, *, env):
    return _fixf_has(cause, ("queue", "taken", "queue-parked"), None, env)

def _fixf_recent(cause, now, *, env):
    """Any fixf for this cause already queued/running, or finished in done within 24 h (duplicate gate)."""
    return _fixf_has(cause, ("queue", "taken", "done"), now - 24 * 3600, env)

def _fixf_landed(item_id, *, env):
    if item_id in env._landed_ids(env.ROOT): return True
    base = _paths.CHAIN.sub("", item_id)
    if any(r.status in ("ok", "no-change") and _paths.CHAIN.sub("", r.job_id) == base for r in history.rows(env.status_file(env.ROOT))[-6000:]):
        return True
    out = env.git(env.ROOT, "branch", "--merged", "HEAD")
    if re.search(rf"\blane/{re.escape(item_id)}-swarm\b", out): return True
    ref = env.lp.lane_ref(env.ROOT, f"lane/{item_id}-swarm")   # archived lanes are not in branch --merged
    return ref.startswith(env.lp.ARCHIVE_REF) and env.git(env.ROOT, "rev-list", "--count", f"HEAD..{ref}").strip() == "0"

def _fixf_brief(cause, info, pri=8, prior=None, *, env):
    tm = env.tele()
    lanes = ", ".join(f"{lane} {n}" for lane, n in sorted(info["lanes"].items(), key=lambda kv: (-kv[1], kv[0]))) or "-"
    hits = env._fixf_code_paths(cause)
    examples, seen = [], set()
    for ex in sorted(info["examples"], key=lambda r: r["ts"], reverse=True):
        key = ex.get("brief_id") or ex["job"]
        if key in seen: continue
        seen.add(key); examples.append(ex)
        if len(examples) == 3: break
    ev = []
    for ex in examples:
        ev.append(f"- brief {ex['brief_id']}: job {ex['job']} lane {ex['lane']} at {ex['ts']}")
        logs = env._fixf_log_lines(ex["job"], ex["lane"], ex.get("brief_id"))
        if logs:
            for l in logs: ev.append("  " + tm.scrub(l.rstrip())[:300])
        else:
            ev.append("  (no out log)")
    text = (f"cwd: {env.ROOT}\nlane: any\npri: {pri}\nby: failures\n"
            f"Fix repeated failure cause `{cause}`: {info['count']} fix-swarm row(s) in the last 24 h.\n"
            f"Counts by lane: {lanes}\n")
    if prior:
        text += f"Prior fix `{prior.get('id') or 'unknown'}` did not hold: 24 h count {prior.get('recur_count', info['count'])}, was {prior.get('baseline', info['count'])}. Read what it changed first, then find what it missed; new evidence below.\n"
    text += ("Code path that raises it (grep the cause string in the box modules and the core owner modules):\n"
             + "".join(f"  {h}\n" for h in (hits or ["no literal match in the box modules or the core owner modules"]))
             + "3 newest example brief ids with the last 15 log lines of each:\n"
             + "\n".join(ev) + "\n"
             + "find the root cause, fix it in code with one test, no workaround config\n")
    return text

def _dir_hit(root, name, item_id, *, env):
    d = pathlib.Path(root) / name
    if not d.is_dir():
        return False
    derived = re.compile(re.escape(item_id) + r"(?:-(?:cont|retry\d*|r\d+))*")
    return any(p.stem == item_id or derived.fullmatch(p.stem) for p in d.glob("*.md"))

def _brief_id(item_id, *, env): return item_id if re.search(r"(?<!\d)\d{8}(?!\d)$", item_id) else f"{item_id}-{time.strftime('%Y%m%d')}"

def _landed_ids(root, *, env):
    p = env.landed_file(root)
    if not p.exists(): return set()
    return {tok.removeprefix("lane/").removesuffix("-swarm") for tok in p.read_text(errors="replace").split()}

def _is_held(root, item_id, *, env):
    root = pathlib.Path(root)
    for name in ("held.txt", "HELD.txt"):
        p = root / name
        if p.exists():
            for line in p.read_text(errors="replace").splitlines():
                parts = line.split()
                if parts and parts[0] in (item_id, f"lane/{item_id}-swarm"):
                    return True
    if (root / "held" / f"{item_id}.md").exists():
        return True
    return any(r.job_id == item_id and r.status == "held" for r in history.rows(env.status_file(root)))

def _duplicate_reason(item_id, root, *, env):
    root = pathlib.Path(root)
    ids = dict.fromkeys((item_id, env._brief_id(item_id)))
    for d, why in (("queue", "already queued"), ("taken", "already running"), ("done", "already finished")):
        if any(env._dir_hit(root, d, i) for i in ids): return why
    landed = env._landed_ids(root)
    if any(i in landed for i in ids): return "already landed"
    if any(env._is_held(root, i) for i in ids): return "held"
    return None

def failure_fixes(st, now=None, *, env):
    """Queue one fixf-<cause>-YYYYMMDD (pri 8) per repeated fix-swarm cause; close landed fixes against their 24 h count."""
    if env._auto_brief_off("fixf"):
        return "fixf auto-briefs off"
    now = time.time() if now is None else now
    tm = env.tele()
    fix, brief = env._fixf_groups(tm, now)
    fx = st.get("fixf") if isinstance(st.get("fixf"), dict) else {}
    out = []
    for cause, rec in sorted(fx.items()):
        if not isinstance(rec, dict): continue
        cur = fix.get(cause, {}).get("count", 0)
        base_n = int(rec.get("baseline", 0) or 0)
        if rec.get("state", "open") != "fixed":
            if rec.get("id") and not rec.get("landed_at") and env._fixf_landed(rec["id"]):
                rec["landed_at"] = now
                out.append(f"fixf landed {rec['id']}")
            if not rec.get("landed_at"): continue
            if cur <= base_n * 0.5:
                if not env.DRY: rec.update(state="fixed", fixed_at=now, low=cur)
                out.append(f"fixf fixed {cause} ({cur}/{base_n})")
                continue
            # the 24 h count still holds pre-fix failures for a while: judge a fix 48 h on
            if not rec.get("fixed_at") and now - float(rec["landed_at"]) < 48 * 3600: continue
        else:   # fixed: it is back only when the count climbs off its low since, not while old rows are still ageing out
            low = min(int(rec.get("low", cur)), cur)
            if not env.DRY: rec["low"] = low
            if cur <= 2 * low: continue
        # the fix did not hold, or a fixed cause came back: a new fix, at most one per cause per day
        last = max(float(rec.get("queued_at") or 0), float(rec.get("requeued_at") or 0))
        if cur < 3 or now - last < 24 * 3600 or env._fixf_open(cause): continue
        new_id = env._fixf_item_id(cause, now)
        if env._duplicate_reason(new_id, env.ROOT): new_id += "-r1"
        text = env._fixf_brief(cause, fix[cause], pri=9, prior=dict(rec, recur_count=cur))
        if env.DRY:
            out.append(f"dry: would re-queue {new_id} pri 9 and append STUCK")
        elif env.add_brief(new_id, text):
            env._stuck_line(new_id, "failures", f"cause {cause} is back: 24h count {cur} (was {base_n} when {rec.get('id')} was queued); re-queued pri 9")
            fx[cause] = {"id": new_id, "queued_at": now, "baseline": cur, "state": "recurred", "pri": 9, "recurs": int(rec.get("recurs", 0)) + 1}
            out.append(f"fixf recurred {cause}: {new_id} pri 9")
    last_lint = st.get("fixf_lint") if isinstance(st.get("fixf_lint"), dict) else {}
    for cause, d in sorted(brief.items()):
        if d["count"] < 3: continue
        if now - last_lint.get(cause, 0) < 24 * 3600: continue
        lanes = ", ".join(f"{lane} {n}" for lane, n in sorted(d["lanes"].items()))
        if not env.DRY:
            env.insight(st, "lint_brief_rule", cause, f"{d['count']} rows ({lanes}); lint-brief rule candidate", "3 rows/24 h",
                    f"brief-blame cause {cause}: {d['count']} rows in 24 h ({lanes}); add a lint-brief rule candidate", now)
            last_lint = dict(last_lint, **{cause: now}); st["fixf_lint"] = last_lint
        out.append(f"lint-brief candidate {cause} ({d['count']})")
    queued = 0
    for cause, d in sorted(fix.items(), key=lambda kv: (-kv[1]["count"], kv[0])):
        if queued >= env.FIXF_MAX_NEW: break
        if d["count"] < 3: continue
        rec = fx.get(cause)
        if isinstance(rec, dict): continue   # tracked causes are handled above
        if env._fixf_open(cause) or env._fixf_recent(cause, now): continue
        item_id = env._fixf_item_id(cause, now)
        if env._duplicate_reason(item_id, env.ROOT): continue
        text = env._fixf_brief(cause, d, pri=8)
        if env.DRY:
            out.append(f"dry: would queue {item_id}"); queued += 1; continue
        if env.add_brief(item_id, text):
            fx[cause] = {"id": item_id, "queued_at": now, "baseline": d["count"], "state": "open", "pri": 8}
            out.append(f"queued {item_id}")
            queued += 1
    if not env.DRY and (fx or "fixf" in st): st["fixf"] = fx
    return "; ".join(out)

def _common_causes_text(now, *, env):
    """Weekly common-causes digest text from the telemetry store (top 3 causes per provider, across vs one provider)."""
    try:
        return env.tele().common_causes_text(now=datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
    except Exception:
        return ""

def failures_digest(st, now=None, *, env):
    """Post at most one bus digest per 24 h, append the weekly common-causes digest (top 3 causes per provider), and run the failure-to-fix loop every tick."""
    now = time.time() if now is None else now
    fix_line = env.failure_fixes(st, now)
    if now - st.get("failures_digest_at", 0) < 24 * 3600: return fix_line
    rows = env.read(env.ROOT / "FAILURES.tsv").splitlines()[1:4]
    if not rows: return fix_line
    if not env.DRY and now - st.get("failures_fb_at", 0) >= 24 * 3600:
        st["failures_fb_at"] = now
        alarms = st.get("fail_alarm") if isinstance(st.get("fail_alarm"), dict) else {}
        fb = getattr(env, "fb", None) or sys.modules[__name__]
        report = env.tele().failures_report(days=1, limit=1000)   # last day only: a fixed class drops out
        cur = {}
        for i, line in enumerate(report.splitlines()[1:]):
            c = line.split("\t")
            if len(c) > 5 and c[5] == "fix-swarm":
                title, n = f"{c[0]} {c[1]}", int(c[2])
                cur[title] = n
                if i < 15:
                    fb.fb_file(title, "bug", "swarm-ops", root=env.ROOT)   # fb_key hashes this text: no counts or ids
                    alarms[title] = n
        opened = fb.read_rows(env.ROOT)
        for row in opened:   # an alarm row filed before fail_alarm tracked it still closes once its class is under threshold
            if row[4] in fb.TERMINAL or "swarm-ops" not in row[2].split(", ") or row[3] != "bug": continue
            title = row[8]
            if title not in alarms and title not in cur and re.fullmatch(r"[a-z0-9_]+ (?:swarm|host|lane|self|provider|restart)", title):
                alarms[title] = 0
        for title in list(alarms):   # a class under its alarm threshold for a full 24 h (the report window) closes its own row
            if cur.get(title, 0) >= 2: continue
            k = fb.fb_key(title)
            row = next((r for r in opened if r[0] == k and r[4] not in fb.TERMINAL), None)
            if row and row[4] not in fb.TERMINAL:
                try: fb.fb_close_row(env.ROOT, k, stale_reason=f"under alarm threshold for 24h: {alarms[title]} -> {cur.get(title, 0)}")
                except (ValueError, KeyError): pass
            alarms.pop(title, None)
        st["fail_alarm"] = alarms
    text = "swarm failures (7d): " + " | ".join(" ".join(r.split("\t")[:3] + r.split("\t")[5:6]) for r in rows)
    weekly = now - st.get("failures_common_at", 0) >= 7 * 86400
    common = env._common_causes_text(now) if weekly else ""
    if common: text += " | " + common
    if env.DRY: return (f"dry: would post failures digest: {text[:200]}" + (f"; {fix_line}" if fix_line else ""))
    to = config.role("launcher")
    if not to or not env.post(st, to, text[:900]): return fix_line or ("site.launcher missing; no post" if not to else "post failed, will retry")
    st["failures_digest_at"] = now
    if weekly and common: st["failures_common_at"] = now
    return f"posted failures digest ({len(rows)} cause(s)) to bus" + (" + common causes" if common else "") + (f"; {fix_line}" if fix_line else "")


# ---- silent lanes: a build lane with finished jobs and zero lands, or a review lane with jobs and zero verdicts, files one owned bug row
LANE_SILENT_MIN_JOBS = 2

def _lane_off(L):
    if not isinstance(L, dict): return True
    try: cap = int(L.get("cap") or 0)
    except (TypeError, ValueError): cap = 0
    return cap <= 0 or any(bool(L.get(k)) for k in ("off", "held", "parked", "spent"))

def _lane_takes_kind(L, kind):
    """True when the lane's `only` list takes jobs of this brief type; empty, rv and build keep their old meaning."""
    only = settings.lane(L, "only") if isinstance(L, dict) else ""
    if not only: return True
    if only == "rv": return kind == "review"
    if only == "build": return kind == "build"
    return kind in settings.only_types(only)


def _lane_recovered(con, lane, kind, opened):
    at = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(opened)) if isinstance(opened, (int, float)) else opened
    if kind == "build":
        try:
            if con.execute("SELECT 1 FROM lands l JOIN jobs j ON j.id=l.job_row_id WHERE j.lane=? AND j.brief_type='build' AND l.ts>=? LIMIT 1", (lane, at)).fetchone(): return True
        except sqlite3.Error: pass
        return bool(con.execute("SELECT 1 FROM jobs WHERE lane=? AND brief_type='build' AND coalesce(landed,0)=1 AND ended>=? LIMIT 1", (lane, at)).fetchone())
    return bool(con.execute("SELECT 1 FROM jobs WHERE lane=? AND brief_type='review' AND coalesce(success,0)=1 AND ended>=? LIMIT 1", (lane, at)).fetchone())

def lane_silent(st, now=None, *, env):
    """Per lane over 24 h from telemetry: build jobs with zero lands, or review jobs with zero verdicts, files one bug row with an owner.
    Rows stay open until a job from that lane lands (build) or gives a verdict (review) again; off and held lanes are ignored."""
    now = time.time() if now is None else now
    tm, since = env.tele(), env._fixf_iso(now, 24)
    try: lanes = (env.sw.load() or {}).get("lanes") or {}
    except Exception: lanes = {}
    holds = env.jload(env.ROOT / "pauses.json", {}).get("holds", {})
    build, review, landed_now = {}, {}, {}
    db = env.telemetry_file(env.ROOT)
    if not db.exists(): return ""
    con = tm.connect(ro=True)
    try:
        for lane, n, lands in con.execute(f"SELECT lane, count(*), coalesce(sum(landed),0) FROM jobs WHERE ended>=? AND ended IS NOT NULL AND brief_type='build' AND {_tv.not_restart_sql()} GROUP BY lane", (since,)):
            build[lane] = (n, lands)
        try:
            for lane, n in con.execute("SELECT j.lane, count(DISTINCT l.brief_id) FROM lands l JOIN jobs j ON j.id=l.job_row_id WHERE j.brief_type='build' AND l.ts>=? GROUP BY j.lane", (since,)):
                landed_now[lane] = n
        except sqlite3.Error: pass
        for lane, n, ok in con.execute(f"SELECT lane, count(*), coalesce(sum(success),0) FROM jobs WHERE ended>=? AND ended IS NOT NULL AND brief_type='review' AND {_tv.not_restart_sql()} GROUP BY lane", (since,)):
            review[lane] = (n, ok)
        tracked = st.get("lane_silent") if isinstance(st.get("lane_silent"), dict) else {}
        fb = getattr(env, "fb", None) or sys.modules[__name__]
        out, owner = [], config.role("swarm") or "swarm-ops"
        for k, rec in sorted(tracked.items()):
            lane, kind = rec.get("lane"), rec.get("kind"); L = lanes.get(lane)
            if _lane_off(L) or env.routing.lane_held(holds, lane, L or {}, now): continue
            if not _lane_takes_kind(L, kind):
                if not env.DRY:
                    try: fb.fb_close_row(env.ROOT, rec["key"], stale_reason=f"lane {lane} is not configured for {kind} jobs")
                    except (ValueError, KeyError): pass
                    tracked.pop(k, None)
                out.append(f"closed {rec.get('key')} {lane} {kind}")
                continue
            opened = rec.get("opened_at", since)
            if not isinstance(opened, str): opened = env._fixf_iso(opened, 0)
            if not _lane_recovered(con, lane, kind, opened): continue
            if not env.DRY:
                try: fb.fb_close_row(env.ROOT, rec["key"], stale_reason=f"lane {lane} {kind} {'landed' if kind == 'build' else 'gave a verdict'} again")
                except (ValueError, KeyError): pass
                tracked.pop(k, None)
            out.append(f"closed {rec.get('key')} {lane} {kind}")
        targets = {f"{lane}|build": (lane, "build", f"lane {lane}: build jobs finished with zero lands in 24h")
                   for lane, (n, lands) in build.items() if n >= LANE_SILENT_MIN_JOBS and not lands and not landed_now.get(lane)
                   and _lane_takes_kind(lanes.get(lane), "build")}
        targets |= {f"{lane}|review": (lane, "review", f"lane {lane}: review jobs with zero verdicts in 24h")
                    for lane, (n, ok) in review.items() if n >= LANE_SILENT_MIN_JOBS and not ok
                    and _lane_takes_kind(lanes.get(lane), "review")}
        for k, (lane, kind, title) in sorted(targets.items()):
            L = lanes.get(lane)
            if _lane_off(L) or env.routing.lane_held(holds, lane, L or {}, now) or k in tracked: continue
            if env.DRY: out.append(f"dry: would file {title}"); continue
            key, _ = fb.fb_file(title, "bug", owner, root=env.ROOT)
            tracked[k] = {"key": key, "lane": lane, "kind": kind, "opened_at": now}
            out.append(f"opened fb-{key} {title}")
        if not env.DRY and (tracked or "lane_silent" in st): st["lane_silent"] = tracked
        return "; ".join(out)
    finally:
        con.close()


# ---- hamster lane feed: up to 6 small text-only review briefs per run into the queue (none when 6 hamster-* are queued),
# for a lane whose tool or gateway is hamster; each a recent landed commit with its diff pasted in, defects only. Seen keys: hamster_seen.txt; makes no model call.
HAMSTER_MAX_LINES, HAMSTER_MAX_DIFF, HAMSTER_CAP = 300, 12000, 6
HAMSTER_END = "\nEnd with one line: REPORT: <findings or none>\n"


def hamster_reviews(seen, root, lane):
    """Newest landed branch first; the branch tip must be one plain commit whose diff fits the prompt."""
    cfg = config.load()
    conf = cfg["repos"]
    lane = settings.effective_lane(lane, cfg)
    ws = pathlib.Path(conf.get("workspace") or "~/workspace").expanduser()
    lf = proof.landed_file(root)
    names = dict.fromkeys(reversed(lf.read_text().split())) if lf.exists() else {}
    for br in names:
        if not br.startswith("lane/"): continue
        for repo in conf.get("public", []) + conf.get("safe", []):   # hamster may see public and safe repos only
            d = ws / repo
            if not (sha := git(d, "rev-parse", "--verify", "-q", f"refs/heads/{br}").strip()): continue
            parents = git(d, "rev-list", "--parents", "-n1", sha).split()
            diff = git(d, "diff", f"{sha}~1", sha) if len(parents) == 2 else ""
            if not diff or len(diff.splitlines()) > HAMSTER_MAX_LINES or len(diff) > HAMSTER_MAX_DIFF or f"rev:{sha}" in seen: break
            subject = git(d, "log", "-1", "--format=%s", sha).strip()
            body = (f"cwd: {d}\nlane: {lane}\nReview this small landed commit from {repo} ({br}, {sha[:10]}): {subject}.\n"
                    "Answer with real defects only (wrong logic, data loss, leaks, broken error paths): file, line, why, and how to show it fails. "
                    "Skip style. You cannot run code; reason from the diff.\n\nDIFF:\n" + diff + HAMSTER_END)
            tid = br.removeprefix("lane/").removesuffix("-swarm"); src = ""
            for dname in ("done", "taken", "queue", "queue-parked"):
                p = root / dname / f"{tid}.md"
                if p.exists():
                    try: src = p.read_text(errors="replace"); break
                    except OSError: pass
            stem = f"hamster-rv-{id_name(pathlib.Path(repo).name)}-{sha[:8]}"
            text = _derived.mark_derived(root, stem, history.with_by(body, f"hamster_feed:{history.brief_owner(tid, src)}"), config.load())
            if "privacy: private" in text[:400]: text = text.replace(f"lane: {lane}\n", "lane: any\n", 1)   # a private review must not pin itself onto a public-only lane
            yield f"rev:{sha}", stem, text
            break


def hamster_feed(root=_ROOT):
    lane = next((n for n, L in config.load()["lanes"].items() if "hamster" in (L.get("tool"), L.get("gateway")) and L.get("cap")), None)
    if not lane:
        print("hamster-feed: no hamster lane with a cap, none added"); return 0
    queued = len(list((root / "queue").glob("hamster-*.md")))
    if (room := HAMSTER_CAP - queued) <= 0:
        print(f"hamster-feed: {queued} hamster briefs queued, none added"); return 0
    seen_file = root / "hamster_seen.txt"
    seen = set(seen_file.read_text().split()) if seen_file.exists() else set()
    picks = list(itertools.islice(hamster_reviews(seen, root, lane), room))  # no doc briefs
    with seen_file.open("a") as f:
        for key, stem, body in picks:
            (root / "queue" / f"{stem}.md").write_text(body); f.write(key + "\n"); print(f"hamster-feed: queued {stem}")
    if not picks: print("hamster-feed: nothing new to queue")
    return 0
