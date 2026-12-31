"""Which finished-job notices wait: routine ones go out as one message per asker, anything needing a decision at once."""
import hashlib
import re

BATCH_S = 1800   # a routine notice waits this long plus a tick while its asker has jobs in flight; one skipped tick stays inside DROP_CATCHUP_S
BATCH_MAX = 18   # jobs in one message
TEXT_MAX = 3900   # the bus refuses a summary over 4000 characters
QUIET = ("ok", "no-change", "reviewed", "noop", "dropped")   # noop turns into stuck (urgent) when it repeats
_SAFE = re.compile(r"[^A-Za-z0-9._:-]")

def clean_key(key):
    """A crss message key: letters, digits and . _ : - only, at most 200 characters."""
    return _SAFE.sub("-", str(key))[:200]

def safe_key(kind, ident, stamp=""):
    """Stable key for one notice: its kind, what it is about (job/campaign) and its result stamp."""
    return clean_key(f"{kind}:{ident}:{stamp}")

def quiet(verdict, rv="", why=""):
    """True when the notice can wait. A failed or stuck job, a review that did not say land, and an operator's drop cannot."""
    if verdict not in QUIET or any(v != "land" for v in rv.split(",") if v): return False
    return not (verdict == "dropped" and re.search(r"(?i)operator:|fail(?:ed)?:", why))

def add(held, tid, base, info, tgt, done, ended, rv, why):
    """Hold one notice. Urgent ones get their own group; a notice already on the bus keeps apart so only its wake is retried.
    Landing notices (routine verdicts) of one asker share one group whatever their bus state, so one verdict read covers the batch."""
    lone = base.startswith(("rv-", "rv2-", "rvb-")) and info["verdict"] != "dropped"   # a review with no build: its verdict is in why
    later = quiet(info["verdict"], rv, why) and not (lone and not re.match(r"\W*land\b", why, re.I))
    held.setdefault((tgt["who"], later, "" if later else tid, False if later else bool(done.get(tgt["who"], {}).get("bus"))), []).append((tid, base, info, tgt, done, ended, rv, why))

def in_flight(root, same_asker, by_of):
    """True while a queued or running brief names this asker: more results are coming, so this one can ride with them."""
    for d in ("queue", "taken"):
        for p in (root / d).glob("*.md"):
            try: who = by_of(p.read_text(errors="replace"))
            except OSError: continue
            if who and same_asker(who): return True
    return False

def flush(root, held, now, *, room, send, mark, line, mailbox_of, by_of, posted, failed, needs=None, pend=None, quiet=None):
    """Send what is due, urgent first (held ones ride along with an asker just woken). Returns how many jobs ran out of room."""
    loud, sent, over = set(), 0, 0
    for (who, later, _, _), items in sorted(held.items(), key=lambda kv: kv[0][1]):
        if quiet is not None:
            silent = [i for i in items if quiet(i)]
            if silent:
                mark(silent, {})
                keep = {id(i) for i in silent}
                items = [i for i in items if id(i) not in keep]
                if not items: continue
        same = lambda n: mailbox_of(n) == mailbox_of(who)
        ends = [i[5] for i in items]
        wake = any(i[3].get("live_s") for i in items)   # bus-row-only targets never wake: they post at once
        plain = all(i[2].get("verdict") == "ok" for i in items)   # only plain ok waits for the digest
        busy = in_flight(root, same, by_of) or (plain and wake and not (needs and needs(who, [i[0] for i in items])))
        if later and who not in loud and now - min(ends) < BATCH_S and len(ends) < BATCH_MAX and busy:
            if pend is not None:
                d = pend.setdefault((root, mailbox_of(who)), {})
                for it in items: d[it[0]] = it
            continue
        if sent >= room: over += len(items); continue
        lines = [line(i[1], i[2]) for i in items[:BATCH_MAX]]
        while len(lines) > 1 and sum(map(len, lines)) + len(lines) > TEXT_MAX - 40: lines.pop()
        items = items[:len(lines)]   # the rest go out on the next tick
        tid, base, info, tgt, done = items[0][:5]
        tids = [i[0] for i in items]
        if len(items) == 1: text, key = f"swarm job {lines[0]}", safe_key("job", tid, items[0][5])
        else:
            text = "\n".join([f"swarm jobs finished ({len(items)}):", *lines])
            ident = "|".join([who, *sorted(f"{i[0]}@{i[5]}" for i in items)])
            key = safe_key("batch", hashlib.sha1(ident.encode()).hexdigest()[:16], max((i[5] or 0) for i in items))
        ok = send(text, key, [tgt], done, now)
        if ok or any(r.get("bus") or r.get("wake") or r.get("gave_up") or r.get("tries") for r in done.values()): mark(items, done)
        if not ok: failed += tids; continue
        posted += tids; sent += 1
        if not later: loud.add(who)
    return over
