"""Supply: module passes queued while a paid plan is under half its month. Every runtime hook arrives in `env`, as in core.queue."""
import hashlib, os, re, subprocess, time

from swarm.core import config as _config, settings
from swarm.core.paths import fit_id
from swarm.core.queue import ID_PLACES, _hdr, _landed_set, base as _base, lanes_with_room, queue_target

SUPPLY_SRC = re.compile(r"\.(py|sh|[cm]?[jt]sx?|rs|go|sol|html?|css)$")
SUPPLY_SKIP = re.compile(r"(^|/)(tests?|__tests__|spec|vendor|node_modules|third_party|dist|build|generated|fixtures|artifacts|archive|examples)/|(^|/)test_|[._-](test|spec)\.|\.min\.", re.I)   # tests, vendored and built files; the rest is site.supply_words
# first lines that mark a copied or generated file (a bare SPDX line does not: hand-written files carry it)
SUPPLY_VENDOR_HEAD = r"copyright \(c\)|@license|sha256 of the original|vendored (from|unchanged)|@generated|do not edit"
SUPPLY_DAYS, SUPPLY_DRY, SUPPLY_JUDGE_S = 14, 3, 24 * 3600   # age since queued (a rename keeps the mtime), so queue wait counts
SUPPLY_BRANCH_DAYS, SUPPLY_RETAKE_DAYS = 2, 3   # unmerged lanes hold a module for 2 days; a pass older than 3 days blocks only until the module changes again
SUPPLY_FLOOR_RETAKE_S = 2 * 3600   # below the queue floor a finished pass may be retaken after 2 h, not 3 days
SUPPLY_GATES = {}


def _gate(name, n=1):
    SUPPLY_GATES[name] = SUPPLY_GATES.get(name, 0) + n


def _gates_line():
    body = ", ".join(f"{k}={v}" for k, v in sorted(SUPPLY_GATES.items())) or "none refused"
    return f"supply queued nothing; gates refused: {body}"


def supply_lanes(R, now, *, env):
    """Paid plan lanes under 50% of their month (no monthly window counts as under, a monthly window with no reading does not) with room now, plus any lane (free and public-only included) that is idle with room; not held, short windows under 90%."""
    rows = list(env.sw.status_rows(1))
    room = set(lanes_with_room(R, now, env=env, rows=rows))
    out = []
    for lane, L in R["lanes"].items():
        if L.get("billing") == "plan" and L.get("cap", 0) > 0 and not env.pool_held(R, lane, rows, now):
            try: q = env.routing.lane_quota(R, lane, env.ROOT, now)
            except Exception: q = None
            if q:
                month = next((w["used_pct"] for w in q["windows"] if w["kind"] == "monthly"), 0)
                if not q["held"] and month is not None and month < 50 and all((w["used_pct"] or 0) < 90 for w in q["windows"] if w["kind"] != "monthly"):
                    out.append(lane); continue
        if lane in room: out.append(lane)
    return out


def vendored(repo, base, paths, *, env):
    """Of paths (the tree of base): those a pass must not edit, being under a VENDORED.md directory (at the root: named in it)."""
    out = set()
    for v in (p for p in paths if os.path.basename(p) == "VENDORED.md"):
        d = os.path.dirname(v)
        text = "" if d else env.git(repo, "show", f"{base}:{v}")
        out |= {p for p in paths if (p.startswith(d + "/") if d else p in text)}
    return out


def marked(repo, base, path, *, env):
    """True when the file says in its first 5 lines that it is not ours to edit. Asked only of a path about to be taken: a git grep over whole trees cost 100 CPU-seconds a tick."""
    head = (env.gq(repo, "show", f"{base}:{path}") or "").split("\n", 5)[:5]
    return bool(re.search(SUPPLY_VENDOR_HEAD, "\n".join(head), re.I))


def marked_many(repo, base, paths):
    """(path, marked) for paths in order, reading blob heads in one git cat-file --batch (one process, not one git show each)."""
    proc = subprocess.Popen(["git", "--no-optional-locks", "-C", str(repo), "cat-file", "--batch"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        for path in paths:
            try:
                proc.stdin.write(f"{base}:{path}\n".encode())
                proc.stdin.flush()
            except OSError:
                yield path, False
                continue
            line = proc.stdout.readline()
            parts = line.split()
            if len(parts) < 3 or parts[1] != b"blob":
                yield path, False
                continue
            try: size = int(parts[2])
            except ValueError:
                yield path, False
                continue
            head = bytearray(); left = size; newlines = 0
            while left > 0 and newlines < 5:
                chunk = proc.stdout.read(min(left, 65536))
                if not chunk: break
                left -= len(chunk); head.extend(chunk); newlines += chunk.count(b"\n")
            while left > 0:
                chunk = proc.stdout.read(min(left, 65536))
                if not chunk: break
                left -= len(chunk)
            proc.stdout.read(1)
            text = "\n".join(bytes(head).decode("utf-8", "replace").split("\n", 5)[:5])
            yield path, bool(re.search(SUPPLY_VENDOR_HEAD, text, re.I))
    finally:
        try:
            proc.stdin.close(); proc.terminate(); proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError): pass


def _shebang(repo, base, path, env):
    """True when the blob's first line is a shebang: an extensionless script is source work, not data."""
    try:
        head = (env.gq(repo, "show", f"{base}:{path}") or "")[:200] if hasattr(env, "gq") else ""
    except Exception:
        return False
    return head.startswith("#!")


def _landed_passes(b, landed):
    pattern = re.compile(r"(?:(?:rbb?|resb?)-(?:.*-)?)?" + re.escape(b) + r"(?:-cont|-retry|-rq|-\d+)*-(?:swarm|train|rs)")
    return (x for x in landed if pattern.fullmatch(x))


def _pass_branches(repo, b, landed, env):
    """Refs of one pass itself: its lane branches (still open or landed), so its own edits never count as a change."""
    out = [l.strip() for l in (env.git(repo, "branch", "--list", f"lane/{b}*") or "").splitlines() if l.strip()]
    return out + [f"lane/{x}" for x in _landed_passes(b, landed)]


def _touched_since(repo, path, t, b, landed, base, env):
    """True when a commit after t (other than the pass's own branches) touched path."""
    own = [o for o in _pass_branches(repo, b, landed, env) if env.gq(repo, "rev-parse", "--verify", "-q", o) is not None]
    neg = ["^" + o for o in own]
    q1 = env.git(repo, "log", "--no-merges", f"--since=@{int(t)}", "--format=", "--name-only", *neg, "--branches=lane/*", "--not", base, "--", path) or ""
    q2 = (env.git(repo, "log", "--no-merges", f"--since=@{int(t)}", "--format=", "--name-only", base, *neg, "--", path) or "") if base else ""
    return any(l.strip() for l in (q1 + q2).splitlines())


def supply_repo(repo, queued, passes, landed, now, *, refill=False, floor=False, env):
    """Module paths of one repo a pass may take now, largest first, and how many. queued: texts of this repo's queued and taken briefs; passes: {base id: (mtime, open, module)} of its supply passes in the last SUPPLY_DAYS."""
    hit = lambda b: any(_landed_passes(b, landed))
    # Below capacity, completed passes still reserve their paths but only live work consumes room.
    judged = sorted((t, b) for b, (t, open_, _) in passes.items() if not open_ and now - t >= SUPPLY_JUDGE_S)[-SUPPLY_DRY:]
    room = (10**6 if floor else int(_config.burn("supply_open", settings.get("fill.supply_open")))) - sum(open_ or (not (refill or floor) and now - t < SUPPLY_JUDGE_S and not hit(b)) for b, (t, open_, _) in passes.items())
    base = env.tidy_base(repo)
    if not base: _gate("base", 1); return [], 0
    if room <= 0: _gate("room", 1); return [], 0
    if not (refill or floor) and len(judged) == SUPPLY_DRY and not any(hit(b) for _, b in judged): _gate("judged", 1); return [], 0
    taken, mod_pass = set(), {}
    for b, (t, open_, m) in passes.items():
        cur = mod_pass.get(m)
        if m and (cur is None or t > cur[0]): mod_pass[m] = (t, open_, b)
    min_age = SUPPLY_FLOOR_RETAKE_S if floor else SUPPLY_RETAKE_DAYS * 86400
    for m, (t, open_, b) in mod_pass.items():
        if open_ or now - t < min_age or not _touched_since(repo, m, t, b, landed, base, env): taken.add(m)
    own_branches = []
    for ref in (env.git(repo, "branch", "--list", "lane/*", "--format=%(refname:short)") or "").splitlines():
        x = ref.strip().removeprefix("lane/")
        if _base(re.sub(r"-(?:swarm|train)$", "", x)) in passes:
            own_branches.append("^" + ref.strip())
    bt = set((env.git(repo, "log", f"--since={SUPPLY_BRANCH_DAYS}.days", "--no-merges", "--format=", "--name-only", "--branches=lane/*", *own_branches, "--not", base) or "").splitlines())
    taken |= bt
    named = set().union(*(env.sw._files_named(t) for t in queued))
    mods = []
    tree = [line.split("\t", 1) for line in env.git(repo, "ls-tree", "-r", "-l", base).splitlines()]
    _gate("branch", len([p for _, p in tree if p in bt]))
    v = env.vendored(repo, base, [p for _, p in tree])
    taken |= v
    _gate("vendored", len(v))
    only, ours = _config.site("supply_only").get(os.path.basename(repo), ""), "|".join([*_config.site("supply_words"), *settings.get("fill.skip_words")]) or r"(?!)"
    for meta, path in tree:
        size = meta.split()[-1]
        if not (size.isdigit() and (512 if (refill or floor) else 2000) <= int(size) <= 400_000): _gate("size", 1); continue
        extless = "." not in os.path.basename(path)
        if not SUPPLY_SRC.search(path) and not extless: _gate("src", 1); continue
        if not re.search(only, path): _gate("only", 1); continue
        if SUPPLY_SKIP.search(path): _gate("skip", 1); continue
        if re.search(ours, path, re.I) or (extless and re.search(ours, path + ".x", re.I)): _gate("ours", 1); continue
        if path in taken: _gate("taken", 1); continue
        if any(env.sw.covers(named, x) for x in (path, os.path.basename(path), f"{repo}/{path}")): _gate("named", 1); continue
        mods.append((int(size), path))
    def gen():
        ordered = [p for _, p in sorted(mods, reverse=True)]
        if hasattr(env, "marked_many"):
            for p, bad in env.marked_many(repo, base, ordered):
                if bad: _gate("marked", 1); continue
                if not SUPPLY_SRC.search(p) and not _shebang(repo, base, p, env): _gate("src", 1); continue
                yield p
            return
        for p in ordered:
            if env.marked(repo, base, p): _gate("marked", 1); continue
            if not SUPPLY_SRC.search(p) and not _shebang(repo, base, p, env): _gate("src", 1); continue
            yield p
    return gen(), room


def supply(st, now=None, *, env):
    """While a paid plan is under 50% and the queue holds under about two hours of work, queue module passes, one per repo in turn."""
    SUPPLY_GATES.clear()
    now = now or time.time()
    R = env.sw.load()
    most = int(settings.get("fill.surge_max", R))
    if most <= 0: return ""
    queued = env.queued_count()
    slots = int(settings.get("schedule.total", R))
    tier, most_queued = int(_config.burn("queue_target", min(40, 10 * slots))), int(_config.burn("supply_max", 60))   # the burn tier sets the floor and the most supply fills to
    target = min(max(queue_target(R, env=env), tier), max(most_queued, tier) if most_queued < 60 else 10**6)
    floor = queued < target and bool(lanes_with_room(R, now, env=env))
    want = min(max(most, slots + 1 - queued), target - queued)
    if floor: want = max(want, min(most_queued, target) - queued)
    lanes = env.supply_lanes(R, now) if want > 0 else None
    if not lanes:
        _gate("lanes" if want > 0 else "want", sum(len(v or []) for v in [(R.get("landing") or {}).get("auto"), (R.get("landing") or {}).get("pr_only")] if v))
        line = _gates_line()
        return f"queue {queued}/{target} below floor; {line}" if floor else line
    cache = {}
    def key(cwd):
        if cwd not in cache:   # a worktree counts as its repo
            common = env.git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").strip() if cwd else ""
            cache[cwd] = os.path.realpath(os.path.dirname(common)) if common.endswith("/.git") else env.sw._repo_key(cwd)
        return cache[cwd]
    briefs, passes = {}, {}
    for d in ("queue", "taken", "done", "queue-parked", "queue-merged"):
        live = d in ("queue", "taken")
        for f in (env.ROOT / d).glob("*.md" if live else "supply-*.md"):
            try: t, text = f.stat().st_mtime, f.read_text(errors="replace")
            except OSError: continue
            h = _hdr(text)
            repo = key(h.get("cwd", ""))
            if live: briefs.setdefault(repo, []).append(text)
            if f.stem.startswith("supply-") and (live or now - t < SUPPLY_DAYS * 86400):
                mine, bid = passes.setdefault(repo, {}), _base(f.stem)
                was_t, was_live, was_mod = mine.get(bid, (0, False, ""))   # one pass: the original and its -cont/-retry
                mine[bid] = (max(t, was_t), live or was_live, h.get("paths") or was_mod)
    landed = _landed_set(env)
    fm, added, turn = env.fillmod(), [], []
    repos = fm.supply_repos(key)
    for repo in sorted(repos, key=lambda r: (max((t for t, _, _ in passes.get(r, {}).values()), default=0), r)):
        mods, room = env.supply_repo(repo, briefs.get(repo, []), passes.get(repo, {}), landed, now, refill=queued <= slots, floor=floor)
        if mods: turn.append([repo, iter(mods), room])
    slug = lambda s: re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    def close(item):
        if close_ := getattr(item[1], "close", None): close_()
    try:
        while turn and len(added) < want:
            for item in list(turn):
                repo, mods, room = item
                path = next(mods, None) if room > 0 and len(added) < want else None
                if path is None:
                    close(item); turn.remove(item); continue
                name = f"{slug(os.path.basename(repo))}-{slug(path)}"
                if len(name) > 48: name = f"{name[:41].rstrip('-')}-{hashlib.sha1(name.encode()).hexdigest()[:6]}"
                core = f"{name}-{time.strftime('%Y%m%d', time.gmtime(now))}"
                tid, n = fit_id("supply-", core), 0
                while any((env.ROOT / d / f"{tid}.md").exists() for d in ID_PLACES):
                    n += 1
                    tid = fit_id("supply-", core, f"-r{n}")   # a retake under the floor gets a new id; base() folds it back to this pass
                kind = "sec" if len(added) % 2 else "hunt"
                prev = [t for t, open_, _ in passes.get(repo, {}).values() if not open_]
                note = fm.repeat_note(repo, max(prev)) if prev else ""
                if env.add_brief(tid, f"cwd: {repo}\nlane: any\ntier: 2\npri: 4\npaths: {path}\n{fm.SUPPLY.format(path=path, focus=fm.FOCUS[kind])}{note}{fm.TAIL}"):
                    added.append(tid); item[2] -= 1
    finally:
        for item in turn: close(item)
    if added: return f"queue {queued}/{target}, under 50%: {', '.join(lanes)}; queued {len(added)}: {', '.join(added)}"
    line = _gates_line()
    return f"queue {queued}/{target} below floor; {line}" if floor else line
