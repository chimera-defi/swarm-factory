"""Refill the queue from the open rows of site.asks_file and from dropped jobs when it runs low or slots sit idle. Off until refill.enabled is set.

Unlike queue.backfill this waits on no model loop. A duty of the ops tick, run before supply so open asks come first.
An item is never queued while it has a live job, a row never after a job that passed its work (a no-change, no-op or probe ending passed nothing), and refill.json caps the tries."""
import calendar, json, pathlib, re, time

from swarm.core.brief import PRIV_REPORT_REL
from swarm.core import config as _config, queue as _queue, settings
from swarm.core.paths import fit_id

HELD_MIN = 10   # queued briefs from which a load hold means "not empty"
ROW_CAP, LEFT_CAP = 10, 10
MAX_TRIES, LEFT_TRIES, RETRY_S = 3, 2, 6 * 3600
PROOF = re.compile(r"\bCLOSE:\s*(?:receipt\s+)?(?:(?:sha|merge):[0-9a-f]{7,40}\b|bus:\d+|hash:[0-9a-f]{8,64}\b|keys:\d+)", re.I)
BLOCKED_OWED = re.compile(r"\s*(operator\b|op\b)", re.I)
PARKED = re.compile(r"BLOCKED-OP|\bPARKED\b|\bSTANDING\b|\bHOLD\b|persistent|operator-blocked|waits? (for|on) (the )?operator", re.I)


def need(queued, running, total, load, load_stop):
    """(refill?, why): a queue held back by host load is full of work, not empty, so nothing is added."""
    usual, most = settings.get("refill.low"), settings.get("refill.full")
    low = int(_config.burn("queue_target", usual))   # the burn tier moves all three: max fills a held queue too, low stops at its target
    full, held = max(most, low) if low >= usual else low, max(HELD_MIN, low) if low > usual else HELD_MIN
    state = f"queue {queued}/{low}, running {running}/{total}, load {load:.0f}"
    if queued >= full: return False, f"full: {state}"
    if queued >= held and load >= load_stop: return False, f"held, not empty: {state} (stop {load_stop:g})"
    if queued < low or total - running > total / 2: return True, state
    return False, f"no need: {state}"


def _due(cells, now):
    """The epoch of the row's dated next check, or None when it has no valid date."""
    m = re.match(r"\s*(\d\d)-(\d\d)(?: (\d\d):(\d\d))? ?(Z|[+-]\d\d)?", cells[-1]) if len(cells) > 7 else None
    if not m: return None
    zone = 0 if m[5] in (None, "Z") else int(m[5])
    try: due = calendar.timegm((time.gmtime(now).tm_year, int(m[1]), int(m[2]), int(m[3] or 0), int(m[4] or 0), 0)) - zone * 3600
    except ValueError: return None
    if now - due > 180 * 86400: due += 365 * 86400   # a January date written in December
    return due


def parked(cells, now):
    """Why an ask row must not be queued: operator-owed, parked, or its next check is more than a week off."""
    if len(cells) < 6: return "malformed"
    if BLOCKED_OWED.match(cells[4]): return "operator"
    if PARKED.search(cells[5][:160]): return "parked"
    due = _due(cells, now)
    if due is not None and due - now > 7 * 86400: return "deferred"   # a dated next look is not parking; a week or more out is
    return ""


def names(rid, ids, rids):
    """True when one of the job ids, or a brief's campaign line, names ask row rid.

    A bare number inside another repo's job id (other-trial-python-1-1223) is not row 1 here: only an
    explicit asks-<rid> token or the swarm's own <prefix>-<rid>-<stamp> id shape names the row."""
    rx = re.compile(r"(?<![0-9A-Za-z])asks?[ \t]*" + re.escape(rid) + r"(?![0-9A-Za-z])", re.I)
    pre = tuple(p.rstrip("-") for p in (*_config.noop_ids(), "bf", "refill", "rv-bf"))
    flat = re.sub(r"[^0-9A-Za-z]", "", rid)
    own = re.compile(r"(?<![0-9A-Za-z])(?:%s)-%s(?![0-9A-Za-z])|(?<![0-9A-Za-z])%s$" % ("|".join(map(re.escape, pre)), re.escape(flat or rid), re.escape(flat or rid)))
    return rid in rids or any(rx.search(i) or own.search(i) for i in ids)


FAMILY = re.compile(r"^(?:refill|rv2?|rvb?|rbb?|rb|resb?|res|land)-", re.I)
NO_WORK = ("no-change", "commits=0")


def brief_rid(bid, text):
    m = re.search(r"(?im)^campaign:[ \t]*asks[ \t]+([0-9A-Za-z]+)", text)
    return m[1] if m else _queue.ask_rid_of(bid, text)


def passed_job(r):
    """True when the job ended with the row's work done: a no-change, no-op or probe ending passed nothing."""
    if len(r) < 4 or r[3] != "ok": return False
    det = " ".join(str(x) for x in r[4:])
    return not det.startswith(("no-change", "commits=0"))


def jobs(env):
    """(live ids, their ask rows, passed ids, their ask rows, every passed id)."""
    rows = env.sw.status_rows(14 * 24)
    live = {f.stem: f for d in ("queue", "taken") for f in (env.ROOT / d).glob("*.md")}
    passed = {r[2] for r in rows if len(r) > 3 and passed_job(r) and not FAMILY.match(r[2])
              and not any(w in " ".join(r[4:]) for w in NO_WORK)}
    live_rids = {brief_rid(i, env.read(f)) for i, f in live.items()}
    done_rids = {brief_rid(i, env.read(env.ROOT / "done" / f"{i}.md")) for i in passed}
    full = {r[2] for r in rows if len(r) > 3 and r[3] in ("ok", "noop", "no_work")}
    return set(live), live_rids - {None}, passed, done_rids - {None}, full


def reports(env):
    """Folder of the reports these briefs write: under the job's cwd so its jailed user can create the file."""
    return pathlib.Path(env.LEDGER).expanduser() / "refill"


def _report_lines(env, rid):
    try: return env.read(reports(env) / f"{rid}.md").splitlines()
    except OSError: return []


def proof_receipt(env, rid):
    """The CLOSE receipt token of this row's refill report, or "" when none proves the row done."""
    for line in _report_lines(env, rid):
        if line.startswith("CLOSE:") and PROOF.search(line):
            m = re.search(r"(?:(?:sha|merge):[0-9a-f]{7,40}\b|bus:\d+|hash:[0-9a-f]{8,64}\b|keys:\d+)", line, re.I)
            return m[0] if m else "receipt"
    return ""


def verdict(env, rid):
    """The row's last refill verdict: receipt (CLOSE proof), operator (line 1 OPERATOR), next (a NEXT step), or ""."""
    lines = _report_lines(env, rid)
    if any(line.startswith("CLOSE:") and PROOF.search(line) for line in lines): return "receipt"
    if lines and lines[0].startswith("OPERATOR:"): return "operator"
    if any(line.startswith("NEXT:") for line in lines): return "next"
    return ""


HOST_PATH = re.compile(r"(?<![\w.-])(?:~|/)[^\s'\"`<>|;,()\[\]]*")


def _row_needs_host(env, rid, row):
    """True when the row's next step needs host files: ask the pin checker when wired, else any host path in the row."""
    check = getattr(env, "host_file_brief", None)
    if callable(check):
        try:
            return bool(check({"id": f"refill-{rid}-x", "cwd": str(env.LEDGER), "brief": row, "opts": {}}))
        except Exception:
            pass
    text = re.sub(r"https?://\S+", "", row or "")
    for raw in HOST_PATH.findall(text):
        p = raw.rstrip(".,:;?!)]}")
        if not p or p in ("/", "~"): continue
        if p.startswith("/") and p.split("/")[1:2] and p.split("/")[1] in ("usr", "bin", "dev", "etc"): continue
        return True
    return False


def brief(env, rid, words, by, stamp, row=""):
    out = reports(env) / f"{rid}.md"
    # Intake scans even quoted text. The row text travels in the brief so a box job needs no live ASKS file.
    excerpt = f" ({words[:300]})"
    if PRIV_REPORT_REL.search(excerpt): excerpt = ""
    row = (row or "").strip()
    if row and PRIV_REPORT_REL.search(row): row = ""
    where = "where: host\n" if not row or _row_needs_host(env, rid, row) else ""
    note = f' Row at queue time: "{row}".' if row else ""
    read = (f" Read the files, commits or PRs the row names. " if row else
            f' Read the line starting "| {rid} |" in {_queue.asks_file()} and the files, commits or PRs it names. ')
    return (f"cwd: {env.LEDGER}\nlane: any\n{where}by: {by}\nframe: scan\nprivacy: private\ncampaign: refill-{stamp}-{by}\noutput: {out}\n"
            f"Move ask {rid} forward{excerpt}.{note}{read}"
            "Check what is really done now (name sha, merge, path:line or live URL seen). Read-only: change no repo, ledger or live file, "
            "send nothing, do not search swarm/work or swarm/out.\n"
            f"Write {out}, at most 20 lines: line 1 is a fixed field \"CLOSE: <receipt token sha:|merge:|bus:>\", \"NEXT: <one concrete step, owner>\" or "
            "\"OPERATOR: <exact step>\". Before proposing OPERATOR, check whether an owner or desk already owns the step (the ask row's owner and owes columns, site owners); "
            "if one does, write NEXT: for that owner instead of an operator step. "
            "If the next step is code or research a swarm job can do, add the full brief for it (cwd: line, lane: any, task). "
            "Reply with line 1 only.\n")


def spent(rec, now, tries, text=None, due=None, rearm=False):
    if not rec: return False
    if now - rec["ts"] < RETRY_S: return True
    if rearm: return False   # its verdict has a NEXT step or its job finished: come back after the cool-off
    if text is not None and rec.get("text") in (None, text) and (due is None or due > now): return True   # checked, row text unchanged, next check not due
    return rec["n"] >= tries


def mark(book, key, now, **extra):
    rec = book.setdefault(key, {"n": 0, "ts": 0})
    rec.update(n=rec["n"] + 1, ts=now, **extra)


def fallback(env):
    """The session named by the rule-3 row of DUE.tsv: it answers for idle slots."""
    for line in env.read(env.ROOT / "DUE.tsv").splitlines():
        f = line.split("\t")
        if len(f) == 4 and f[2] == "rule-3": return f[1]
    return ""


def unowned_text(text, names):
    """True when a path in the text is inside code nobody owns."""
    return any(re.search(rf"(?<![\w.-]){re.escape(n)}/|/{re.escape(n)}(?![\w-])", text) for n in names)


def _ledger_changed(env):
    """Latest mtime of the ledger files an ask row lives in."""
    changed = 0.0
    for name in _queue.ledger_file_names():
        try: changed = max(changed, (pathlib.Path(env.LEDGER) / name).stat().st_mtime)
        except OSError: pass
    return changed


def probe_stamps(env, rids):
    """{ask rid: newest probe epoch, or True when an undated probe keeps refusing} from one status scan."""
    flats = {rid: re.sub(r"[^0-9A-Za-z]", "", rid) for rid in rids}
    out = {}
    for r in env.sw.status_rows(14 * 24):
        if len(r) < 4 or r[3] != "ok": continue
        jid = str(r[2] or "")
        if not jid.startswith("refill-"): continue
        det = " ".join(str(x) for x in r[4:]).lower()
        if not (det.startswith(("no-change", "commits=0")) or "read-only" in det[:80]): continue
        ep = _queue._history.row_stamp(r)[0]
        for rid, flat in flats.items():
            if jid.startswith(f"refill-{flat}-") or re.search(rf"(?<![0-9A-Za-z]){re.escape(rid)}(?![0-9A-Za-z])", jid):
                if ep is None:
                    out[rid] = True
                elif out.get(rid) is not True:
                    cur = out.get(rid)
                    if cur is None or ep > cur:
                        out[rid] = ep
    return out


def rows(env, st, now, busy, stamp):
    """Queue a read-only check for up to row_cap (burn tier, else ROW_CAP) open ask rows that have no job; -> (ids, skips)."""
    live, live_rids, passed, done_rids, full = busy
    sessions, boss, unowned = env.live_sessions(), fallback(env), env.unowned_names()
    book, ids, skips = st.setdefault("rows", {}), [], {}
    cap = int(_config.burn("row_cap", ROW_CAP))
    found = [r for r in env.open_rows() if not r[3].startswith("- [ ]")]
    stamps = probe_stamps(env, [str(r[0]) for r in found])
    ledger_changed = _ledger_changed(env)
    for rid, words, check, line in sorted(found, key=lambda r: book.get(str(r[0]), {}).get("n", 0)):
        rid, cells, words = str(rid), line.split(" | "), str(words or "")
        res = stamps.get(rid)
        probe = res is True or (isinstance(res, (int, float)) and ledger_changed <= res + 5)
        due = _due(cells, now)
        rec, seen = book.get(rid), verdict(env, rid)
        done_proof = seen == "receipt" and (names(rid, passed, done_rids) or bool(rec and rec.get("text") == words))
        rearm = seen == "next" or bool(rec and rec.get("id") in full)
        why = (parked(cells, now) or (seen == "operator" and "operator")
               or (names(rid, live, live_rids) and "live job") or (done_proof and "receipt")
               or (probe and "probe no-change")
               or (spent(rec, now, MAX_TRIES, text=words, due=due, rearm=rearm) and "tried") or "")
        if not why and len(ids) >= cap: why = "over cap"
        if not why and unowned and (unowned_text(line, unowned) or ((repo := env.repo_of(f"{check} {words}")) and env.repo_name(repo) in unowned)): why = "unowned repo"
        if why:
            skips[why] = skips.get(why, 0) + 1
            continue
        owner = (cells[3].split() or [""])[0].strip(",;")
        by = owner if owner in sessions else boss
        bid = fit_id("refill-", f"{re.sub(r'[^0-9A-Za-z]', '', rid)}-{stamp}")
        ok = env.add_brief(bid, brief(env, rid, words, by or "swarm-refill", stamp, row=line))
        if not env.DRY: mark(book, rid, now, id=bid, text=words)
        if ok:
            if not env.DRY:
                try: (reports(env) / f"{rid}.md").unlink(missing_ok=True)   # the box brings the new report back to this path
                except OSError: pass
            ids.append(bid)
        else:
            skips["add refused"] = skips.get("add refused", 0) + 1
    return ids, skips


def leftovers(env, st, now, busy):
    """Jobs that ended requeued, bounced or stopped with no successor go back on the queue, up to LEFT_CAP."""
    live, _, _, _, passed = busy
    done = {env.base(i) for i in passed} | {env.base(i) for i in live}
    book, pick = st.setdefault("left", {}), {}
    for r in env.drop_rows():
        key = env.base(r["brief"])
        if r["disposition"] == "needs-requeue" and key not in done and key not in pick and not spent(book.get(key), now, LEFT_TRIES):
            pick[key] = r
        if len(pick) >= LEFT_CAP: break
    ids = []
    for bid, state, detail in env.requeue_rows(list(pick.values())):
        if not env.DRY: mark(book, env.base(bid), now, state=state)
        if state in ("queued", "dry"): ids.append(next((w for w in detail.split() if "-cont" in w), bid).rstrip(":"))
    return list(dict.fromkeys(ids))   # a dry requeue_needs reports each row twice


def unlanded(env, st, now, stamp):
    """Once a day: one job that says what blocks each done-but-not-landed branch (a re-run would only duplicate the work)."""
    day, boss = time.strftime("%Y%m%d", time.gmtime(now)), fallback(env)
    out = env.ROOT / f"unlanded-{day}.md"   # under the job's cwd: the jailed job user can write it here
    if out.exists(): return []
    live = {f.stem for d in ("queue", "taken") for f in (env.ROOT / d).glob("*.md")}
    if any(i.startswith("refill-unlanded-") for i in live): return []
    book = st.get("unlanded")
    if not isinstance(book, dict): book = st["unlanded"] = {}
    if spent(book.get(day), now, MAX_TRIES): return []
    bid = f"refill-unlanded-{stamp}"
    ok = env.add_brief(bid, f"cwd: {env.ROOT}\nlane: any\nwhere: host\nby: {boss or 'swarm-refill'}\nprivacy: private\noutput: {out}\n"
                       "Read-only. `swarm status` counts build jobs done but not landed. List each (job, branch, repo) with what blocks it "
                       "(no review, verdict fix, conflict, owner lands, already on main) from the land ledgers and git. Change nothing, "
                       f"do not search work/ or out/.\nWrite {out}, at most 30 lines, one per job with the next step and owner.\n")
    if ok and not env.DRY: mark(book, day, now, id=bid)
    return [bid] if ok else []


def reviews(env, st, now):
    """Queue reviews for unmerged branches with no review yet (reuses the groom_unreviewed duty)."""
    groom = getattr(env, "groom_unreviewed", None)
    if not groom: return 0
    try: line = groom({}, now, env=env) or ""
    except Exception: return 0
    m = re.search(r"groom_unreviewed: rv (\d+)", line)
    return int(m[1]) if m else 0


def run(*, env, now=None, with_reviews=True):
    """One pass; returns the log line."""
    now = time.time() if now is None else now
    R = env.sw.load()
    if not settings.get("refill.enabled", R): return ""
    queued = env.queued_count(supply=False)   # module passes must not hide a queue with no ask work
    running = len(list((env.ROOT / "taken").glob("*.md")))
    wanted, why = need(queued, running, settings.get("schedule.total", R), env.load1(), settings.load_stop(R))
    if not wanted: return why
    st = env.jload(env.ROOT / "refill.json", {})
    stamp = time.strftime("%m%d%H%M", time.gmtime(now))
    busy = jobs(env)
    ids, skips = rows(env, st, now, busy, stamp)
    left = leftovers(env, st, now, busy)
    extra = unlanded(env, st, now, stamp)
    rev = reviews(env, st, now) if with_reviews else 0
    st.pop("wake", None)   # nobody is woken at queue time: the done notice names the report (core/notify._line)
    env.put("refill.json", json.dumps(st))
    return (f"{why}; rows {len(ids)}: {' '.join(ids) or '-'}; leftovers {len(left)}: {' '.join(left) or '-'}; "
            f"unlanded {' '.join(extra) or '-'}; skipped " + (", ".join(f"{n} {k}" for k, n in sorted(skips.items())) or "none") + f"; reviews {rev}")
