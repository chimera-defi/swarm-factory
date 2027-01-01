"""Class every dropped.tsv row (landed, replaced, waiting, LOST, operator, closed): the table of `swarm drops` and the redo briefs for LOST work."""

import bisect, concurrent.futures, datetime as dt, functools, os, pathlib, re, time
from swarm.core.landing import state as _landing_state
from swarm.core.paths import fit_id
from swarm.core.requeue import (  # noqa: F401 (the audit and its hooks are one surface to callers)
    PLACES, _HOOKS, _branch_name, _status, action_lines, base, branch_names, by_base, git_text, known_ids, lp, normalize_header_order, read_briefs, repair_legacy, repo_candidates, requeue_needs, scan, source_record, status_events, successor_job)

CLASSES = ("landed", "replaced-landed", "replaced-waiting", "LOST", "operator", "closed")
_IDX = None   # per-pass snapshot tip index set by classify_dropped: branch lookups skip the repos that cannot hold the branch
CLASSIFY_DAYS = 30
_REVIEW = re.compile(r"(?:hamster-)?rv(?:\d+|b)?-")
_VERDICT = re.compile(r"(?i)rejected\b.*\bverdict\b")
_NO_VALUE = re.compile(
    r"(?i)\bpure regression\b|\bno behaviou?r change|\bchanges? no behaviou?r|\bempty (?:rebases?|branch|range|diff|commits?)\b|\bduplicates? (?:of|the same)\b|\b(?:is|are) (?:an? )?duplicates?\b"
)
_GENERATED = re.compile(
    r"(?i)rejected\b.*(?:\bprobe (?:output|file|log)\b|\bsandbox artifacts\b|\bonly adds a generated\b|\bscratch (?:out/)?REPORT\.md|\brebase batch report\b)"
)
_CHAINX = re.compile(r"(?:-cont|-retry|-rq|-again\d*)+$")
_PREFX = re.compile(r"^(?:rv\d*|resb?|rbb?)-")
_SNIP = re.compile(r"(?:-(?:swarm|train|rs))+$")
_DROP_ROW_SFX = re.compile(r"-(?:fix|land)$")
_COLLISION_SUFFIX = re.compile(r"^(.*\d)-?[a-z]$")
_HEX = re.compile(r"(?=[0-9a-f]*\d)[0-9a-f]{7,40}")
_MERGED = re.compile(r"\b(?:merged|landed)(?: as| at| in)? (" + _HEX.pattern + r")\b")
_NEGATED = re.compile(r"(?i)(?:\b(?:not|never|be|cannot)|n['’]t)(?:\s+\w+){0,2}\s+$")
_NEG_WORD = r"(?:not|never|no|none|nothing|neither|nor|without|nowhere|cannot|can['’]t|won['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t|hasn['’]t|haven['’]t|didn['’]t|doesn['’]t|don['’]t)"
_ON_MAIN_PRE = re.compile(r"(?i)\b" + _NEG_WORD + r"\b(?:\s+[^\s.;,:]+){0,3}\s*$")
_ON_MAIN = re.compile(
    r"(?i)\b(?:already\s+)?(?:landed|merged|ported|fixed|present|carried|reworked|covered)\b(?:\s+(?![^\s]*\b" + _NEG_WORD + r"\b)\S+){0,3}?\s+(?:on|in|into|to)\s+(?:main|master)\b"
    r"|\b(?:is|are|was|were|already)\s+(?:already\s+)?(?:on|in)\s+(?:main|master)\b"
    r"|\b(?:main|master)\s+(?:already\s+)?(?:has|keeps|carries|contains|holds|lends)\b"
    r"|\b(?:main|master)\s+(?:already\s+)?(?:got|received|took|merged|landed|fixed|ported)\s+(?:it|this|the|that|these|those|them|its|her|his|our|their|all|every)\b"
    r"|\bon\s+(?:main|master)\s+(?:already\s+)?(?:links?|includes?|records?|mentions?|covers?|shows?|lists?)\b"
    r"|\bon\s+(?:main|master)\s*:"
    r"|:\s*on\s+(?:main|master)\s*$"
)
_NEG_MAIN = re.compile(
    r"(?i)\b(?:has|keeps|carries|contains|holds|lends)\s+(?:no|none|nothing|not|never)\b"
    r"|\b(?:nothing|none|no one|nobody|not|never|neither|no)\s+(?!only\b)(?:\w+\s+){0,2}?(?:is|are|was|were)\b"
)

_REPLACEMENT_SHA = re.compile(r"(?i)\b(?:replaced|superseded|covered)\s+by\b[^.;\n]*?\b(" + _HEX.pattern + r")\b")
_LANDED_VIA_SHA = re.compile(r"(?i)\b(?:landed|merged)\s+via\s+commits?\s+(" + _HEX.pattern + r")\b")
_CLOSED_RESULT = re.compile(
    r"(?i)\breport[- ]only\b|\bnot landable\b|\bnothing to land\b|\bdo not use\b"
    r"|\breviews?\s+(?:already\s+)?(?:ruled|said)\s+drop\b|\b(?:hamster-)?rv2?(?:-[\w.-]+)?\s+verdict\s+drop\b"
    r"|\breport files?\b(?:(?!\bnot\b)[^.;\n]){0,80}\bonly\b|\bno code\b(?!\s+(?:or\s+tests?\s+)?(?:yet|needed|required))(?:\s+or\s+tests?\b)?"
)


def _brief_id(n):
    x = _branch_name(n)
    parts = x.split("/")
    if len(parts) > 1 and parts[0] in ("lane", "land", "train"):
        x = "/".join(parts[1:])
    return _SNIP.sub("", x)


def _canon_brief(n):
    t = _brief_id(n)
    while (x := _PREFX.sub("", _CHAINX.sub("", t))) != t:
        t = x
    return _landing_state.norm_tid(t)


def _is_succ(c, o):
    cr, oraw = _brief_id(c), _brief_id(o)
    cc, oc = _canon_brief(c), _canon_brief(o)
    if not (cc == oc or cc.endswith("-" + oc) or oc.endswith("-" + cc) or successor_job(cc, oc)):
        return False
    return (
        (cr != oraw and bool(_CHAINX.search(cr)))
        or cr.startswith(("res-", "resb-", "rb-", "rbb-"))
        or (cr.startswith(("rv-", "rv2-")) and oraw.startswith(("rv-", "rv2-")))
        or (oraw.startswith(("rv-", "rv2-")) and cr == oc)
        or (successor_job(oc, cc) and cc != oc)
    )


def _pooled(fn, items):
    """fn over items, several at once: the time goes into git processes, and one after another `swarm drops` took minutes."""
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        return list(ex.map(fn, items))


def _checkout(cwd):
    """The repo a brief's cwd sits in, a worktree read as its main checkout; "" when gone. Read from disk: thousands of briefs name a cwd, and a git call each took minutes."""
    p = pathlib.Path(os.path.realpath(cwd))
    if not p.is_dir():
        return ""
    for d in (p, *p.parents):
        dot = d / ".git"
        if dot.is_dir():
            return str(d)
        if dot.is_file():
            gitdir = pathlib.Path(os.path.join(d, dot.read_text(errors="replace").removeprefix("gitdir:").strip()))
            if not gitdir.is_dir():
                return ""
            main = gitdir.parent.parent
            return str(main.parent) if gitdir.parent.name == "worktrees" and main.name == ".git" else str(d)
    return ""


def _snaps(conf, briefs):
    seen, out = set(), []
    for p in [*repo_candidates(conf or {}), *sorted({_checkout(c) for c in {r["header"].get("cwd", "") for r in briefs.values()} if c})]:
        if not p:
            continue
        p = os.path.realpath(os.path.expanduser(str(p)))
        if p in seen or not os.path.isdir(p):
            continue
        seen.add(p)
        g = git_text(p, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        if g and (g == p or g not in seen):
            seen.add(g)
            out.append(os.path.dirname(g) if os.path.basename(g) == ".git" else p)
    return {rp: got for rp, got in zip(out, _pooled(lambda rp: _HOOKS["lp"].snapshot(rp, _HOOKS["rebase"].default_branch(rp)), out)) if got}


def _exists(br, snaps, root):
    """True for a live branch, and for an archived one that still holds the commit STATUS names: archiving never makes work look gone."""
    lp = _HOOKS["lp"]
    idx = _IDX
    if idx is None:
        if any(br in s[2] for s in snaps.values()):
            return True
        old = [(rp, s[1], s[2][lp.ARCHIVE_REF + br]) for rp, s in snaps.items() if lp.ARCHIVE_REF + br in s[2]]
    else:
        names, tip_index = idx
        if br in names:
            return True
        old = [(rp, snaps[rp][1], snaps[rp][2][lp.ARCHIVE_REF + br]) for rp in tip_index.get(lp.ARCHIVE_REF + br, ())]
    sha = lp.status_shas(_status(root)).get(lp._tid(br), "") if old else ""
    return any(not sha or tip.startswith(sha) or (full := lp._rev(rp, sha)) and lp.holds(rp, tip, full, msha) for rp, msha, tip in old)


def _folded(root):
    return {c[1]: c[0] for c in _HOOKS["lstate"].tsv_rows(pathlib.Path(root) / "queue-merged" / "INDEX.tsv") if len(c) >= 2}


def _landed(br, snaps, cache, root, memo=None):
    br = _branch_name(br)
    if memo is not None and br in memo:
        return memo[br]
    ok = _landed_scan(br, snaps, cache, root)
    if memo is not None:
        memo[br] = ok
    return ok


def _scan_repos(br, snaps, idx):
    """The snapshot repos whose tips hold br (live or archived), in snapshot order."""
    lp = _HOOKS["lp"]
    names, tip_index = idx
    arch = lp.ARCHIVE_REF
    base = br.removeprefix(arch)
    order = {rp: i for i, rp in enumerate(snaps)}
    seen, out = set(), []
    for nm in dict.fromkeys((br, arch + base)):
        for rp in tip_index.get(nm, ()):
            if rp not in seen:
                seen.add(rp)
                out.append(rp)
    out.sort(key=lambda rp: order[rp])
    return [(rp, snaps[rp]) for rp in out]


def _landed_scan(br, snaps, cache, root):
    lp, status = _HOOKS["lp"], _status(root)
    repos = _scan_repos(br, snaps, _IDX) if _IDX is not None else list(snaps.items())
    for rp, (main, msha, tips, merged) in repos:
        name = br if br in tips else lp.ARCHIVE_REF + br.removeprefix(lp.ARCHIVE_REF)
        tip = tips.get(name)
        live = not name.startswith(lp.ARCHIVE_REF)
        if not tip or live and br not in merged and not lp.landing(root, rp, br, tip, msha)[0]:
            continue
        k = f"{rp}\0{name}\0{tip}\0{msha}" + (f"\0{lp.status_shas(status).get(lp._tid(br), '')}" if not live else "")
        if cache is not None and k in cache:
            if cache[k]:
                return True
            continue
        ok = (lp.landed_proof(rp, br, main, status_file=status) if live else lp.archived_job(rp, lp.lane_name(name), tip, msha, status))[0]
        if cache is not None:
            cache[k] = bool(ok)
        if ok:
            return True
    return False


def _open_work(br, raw, snaps, cache=None):
    """True when the row's own branch still holds something main lacks; cached per tip and main, as every tick asks."""
    lp = _HOOKS["lp"]
    cands = dict.fromkeys((_branch_name(br), f"lane/{raw}-swarm", f"held/{raw}-swarm", f"held/{raw}"))
    if _IDX is not None:
        hits = []
        for b in cands:
            hits += _scan_repos(b, snaps, _IDX)
        seen, repos = set(), []
        order = {rp: i for i, rp in enumerate(snaps)}
        for rp, s in hits:
            if rp not in seen:
                seen.add(rp)
                repos.append((rp, s))
        repos.sort(key=lambda rs: order[rs[0]])
    else:
        repos = list(snaps.items())
    for rp, (_main, msha, tips, merged) in repos:
        for b in cands:
            name = b if b in tips else lp.ARCHIVE_REF + b
            if name not in tips or b in merged or name != b and lp._on(rp, tips[name], msha):
                continue
            k = f"{rp}\0{name}\0{tips[name]}\0{msha}\0same"
            same = cache[k] if cache is not None and k in cache else lp.same_tree(rp, msha, tips[name])
            if cache is not None:
                cache[k] = same
            if not same:
                return True
    return False


def _sha_landed(sha, snaps, memo=None):
    if memo is not None and sha in memo:
        return memo[sha]
    ok = any(_HOOKS["lp"]._on(rp, sha, s[1]) for rp, s in snaps.items())
    if memo is not None:
        memo[sha] = ok
    return ok


def _merged_sha(reason):
    """The sha a reason says the work merged as; "" for "not yet merged at", "has not been landed in", "to be merged as"."""
    return next((m[1] for m in _MERGED.finditer(reason) if not _NEGATED.search(reason[: m.start()])), "")


def _positive(rx, text):
    """A regex hit not immediately negated: "not on main" and "is not report-only" do not close the work."""
    return any(not _NEGATED.search((text or "")[: m.start()]) for m in rx.finditer(text or ""))


def _on_main_hit(reason):
    """A positive on-main claim: prefix-negated ("not on main") or contradicted inside the hit ("main has no port",
    "nothing is in main yet") does not close the work."""
    t = reason or ""
    negs = list(_NEG_MAIN.finditer(t))
    for m in _ON_MAIN.finditer(t):
        if _NEGATED.search(t[: m.start()]) or _ON_MAIN_PRE.search(t[: m.start()]):
            continue
        a, b = m.span()
        if any(n.start() < b and n.end() > a for n in negs):
            continue
        return True
    return False


def _sha_clause_neg(reason, sha):
    """True when the clause naming sha says it never landed: "replaced by X which is not on main" stays LOST."""
    t = reason or ""
    i = t.find(sha)
    if i < 0:
        return False
    j = i + len(sha)
    end = len(t)
    for sep in (".", ";", "\n"):
        k = t.find(sep, j)
        if k != -1:
            end = min(end, k)
    return bool(re.search(r"(?i)\bnot\s+on\s+(?:main|master)\b|\bnever\s+landed\b|\bnot\s+landed\b", t[j:end]))


def _replacement_sha(reason):
    """The sha a reason gives for reviewed replacement work; "" when the replacement is named but has no commit."""
    sha = next((m[1] for m in _REPLACEMENT_SHA.finditer(reason or "") if not _NEGATED.search((reason or "")[: m.start()])), "")
    return "" if sha and _sha_clause_neg(reason, sha) else sha


def _landed_via_sha(reason):
    """The first sha a reason says the work landed via."""
    sha = next((m[1] for m in _LANDED_VIA_SHA.finditer(reason or "") if not _NEGATED.search((reason or "")[: m.start()])), "")
    return "" if sha and _sha_clause_neg(reason, sha) else sha


def _ready(root):
    return {_branch_name(x) for x in _HOOKS["lstate"].ready_branches(root)}


def _report_only(bid, text):
    if re.match(r"^(?:research|report|study|docs2?|readonly|doc)-", (bid or "").lower()):
        return True
    t = (text or "").lower()
    return bool(
        re.search(r"\b(?:read[- ]only|doc[- ]only|docs[- ]only|no code|research|report only|report-only|write a report|study)\b", t)
        and not re.search(r"\b(?:fix|implement|commit|edit|patch)\b", t)
    )


def _succs(reason, succ):
    return list(dict.fromkeys(x.strip() for x in (succ, _HOOKS["dr"].successor_id(reason)) if (x or "").strip() not in ("", "-")))


def _index(ids):
    can, suf = {}, {}
    for i in ids:
        c = _canon_brief(i)
        can.setdefault(c, set()).add(i)
        p = c.split("-")
        for k in range(1, len(p) + 1):
            suf.setdefault("-".join(p[k - 1 :]), set()).add(i)
    for c, members in list(can.items()):
        m = _COLLISION_SUFFIX.match(c)
        if m and m[1] in can:
            can[m[1]] |= members
    return can, suf


def _family(idx, x):
    can, suf = idx
    c = _canon_brief(x)
    p = c.split("-")
    out = set(can.get(c, ())) | set(suf.get(c, ()))
    for k in range(1, len(p)):
        out |= can.get("-".join(p[k:]), set())
    return out


class _Ctx:
    """Shared state the drop classifiers read: parsed rows, indexes, snapshots and caches."""

    def __init__(self, root, lp, dr, briefs, last, oks, byraw, folded, recidx, allidx, sidx, snaps, cache, ready, all_tips, exists, landed_memo=None, idx=None):
        self.root, self.lp, self.dr = root, lp, dr
        self.briefs, self.last, self.oks, self.byraw, self.folded = briefs, last, oks, byraw, folded
        self.last_keys = sorted(last)
        self.last_pos = {j: i for i, j in enumerate(last)}
        self.recidx, self.allidx, self.sidx = recidx, allidx, sidx
        self.snaps, self.cache, self.ready = snaps, cache, ready
        self.all_tips, self.exists = all_tips, exists
        self.landed_memo = {} if landed_memo is None else landed_memo
        self.idx = idx
        self.sha_memo = {}


def _load_events(root, days, now):
    events, _ = status_events(root, days, dt.datetime.fromtimestamp(now, dt.timezone.utc))
    events.sort(key=lambda e: e["ordinal"])
    return events


def _load_conf(conf):
    if conf is not None:
        return conf
    try:
        return _HOOKS["routing"].load()
    except (Exception, SystemExit):
        return {}


def _status_summary(events):
    last, oks = {}, set()
    for e in events:
        r = e["row"]
        if len(r) > 3 and r[2] != "-":
            last[r[2]] = (r[3], "\t".join(r[4:]), e["time"])
            if r[3].startswith("ok"):
                oks.add(r[2])
    return last, oks


def _read_dropped(root):
    parsed, byraw = [], {}
    try:
        lines = (root / "dropped.tsv").read_text(errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        br, reason, succ = (x.strip() for x in (line.split("\t") + ["", "", ""])[:3])
        raw = _brief_id(br) if br and br != "-" else ""
        if raw and not re.search(r"-(?:swarm|train|rs)$", br):
            raw = _DROP_ROW_SFX.sub("", raw)
        rec = dict(branch=br, reason=reason, successor=succ, brief=raw)
        parsed.append(rec)
        if raw:
            byraw[raw] = rec
    newest = {r["branch"]: r for r in parsed}   # a later record of a job's own branch corrects the earlier ones; its -train and -fix rows are also written for the base job
    parsed = [r for r in parsed if not r["branch"].endswith("-swarm") or newest[r["branch"]] is r]
    return parsed, byraw


def _drop_events(events):
    return {e["row"][2]: ("\t".join(e["row"][4:]), e["time"]) for e in events if len(e["row"]) > 3 and e["row"][3] == "dropped"}


def _branches_for(node, mrecs):
    raw = _brief_id(node)
    tid = _landing_state.resolver_tid(raw) if raw.startswith(("rv-", "rv2-", "res-", "resb-", "rb-", "rbb-")) else _landing_state.norm_tid(raw)
    out = [f"lane/{x}-{s}" for x in dict.fromkeys((raw, tid)) for s in ("swarm", "train", "rs")]
    for rec in mrecs:
        out += ([_branch_name(b)] if (b := rec["header"].get("branch")) else []) + [
            _branch_name(b) for b in branch_names(rec) if _branch_name(b).startswith("lane/")
        ]
    return list(dict.fromkeys(out))


def _queue_known(raw, ctx):
    return (
        raw in ctx.briefs
        or raw in ctx.last
        or raw in ctx.byraw
        or raw in ctx.folded
        or any(f"{p}lane/{raw}-{s}" in ctx.all_tips for p in ("", ctx.lp.ARCHIVE_REF) for s in ("swarm", "train", "rs"))
    )


def _chain_ids(ctx, raw):
    """Successor ids whose own branch name is raw plus a chain suffix, over the sorted STATUS keys (bisect, not a scan)."""
    keys = ctx.last_keys
    lo = bisect.bisect_left(keys, raw)
    hi = bisect.bisect_right(keys, raw + "\uffff")
    out = []
    for j in keys[lo:hi]:
        if j != raw and j.startswith(raw) and _CHAINX.fullmatch(j[len(raw) :]):
            out.append(j)
    pos = getattr(ctx, "last_pos", None)
    if pos is not None:
        out.sort(key=lambda j: pos[j])
    return out


def _evaluate(ctx, node, origin, seen, no_code):
    """judge's answer; a LOST one is checked against the successor's own rows, and a successor the queue never had is "outside"."""
    got, raw = _judge(ctx, node, origin, seen, no_code), _brief_id(node)
    eligible = got[0] == "LOST" and raw not in seen and "/" not in raw and "@" not in node and not _HEX.fullmatch(raw)
    if not eligible:
        return got
    if not _queue_known(raw, ctx):
        return "outside", f"successor {raw} is not a queue job"
    chain = _chain_ids(ctx, raw)
    for j in [raw, *sorted(chain, key=lambda j: ctx.last[j][2], reverse=True)[:1]]:
        state, detail, _tm = ctx.last.get(j, ("", "", 0))
        if (state.startswith("ok") or j in ctx.oks) and (no_code or ctx.exists(f"lane/{j}-swarm")):
            return "replaced-waiting", f"successor {j} ran ok"
        if state == "dropped" and ctx.dr.parse_why(detail)[0] in ("operator", "void"):
            return "operator", f"successor {j} closed ({detail.split(chr(9))[0]})"
        subs = [s for s in _succs(detail, "") if _brief_id(s) != raw] if state in ("dropped", "skipped") else []
        if subs and (r := best([_evaluate(ctx, s, origin, seen | {raw}, no_code) for s in subs]))[0] != "LOST":
            return r
    return _evaluate(ctx, ctx.folded[raw], origin, seen | {raw}, no_code) if raw in ctx.folded else got


def _judge_ref(ctx, node, ref, sha):
    if sha and _sha_landed(sha, ctx.snaps, ctx.sha_memo):
        return "replaced-landed", f"{sha} on main"
    if _landed(ref, ctx.snaps, ctx.cache, ctx.root, ctx.landed_memo):
        return "replaced-landed", f"{ref} landed"
    return ("replaced-waiting", f"successor branch {ref} exists") if ctx.exists(ref) else ("LOST", f"successor branch {node} missing")


def _judge_dropped(ctx, raw, origin, seen, no_code, drow):
    kind, target = ctx.dr.parse_why(drow["reason"])
    if kind == "landed" and target and _sha_landed(target, ctx.snaps, ctx.sha_memo):
        return "replaced-landed", f"{target} landed"
    if kind in ("operator", "void") or drow["reason"].strip().lower() == "void":
        return "operator", f"successor {raw} closed ({drow['reason']})"
    subs = _succs(drow["reason"], drow["successor"])
    return (
        best([_evaluate(ctx, s, origin, seen, no_code) for s in subs])
        if subs
        else ("LOST", f"successor {raw} dropped ({drow['reason']})")
    )


def _judge_status(ctx, raw, origin, mrecs, brs, no_code, seen):
    sids = [j for j in _family(ctx.sidx, raw) if j != origin]
    state, detail, _tm = max((ctx.last[j] for j in sids if j in ctx.last), key=lambda x: x[2], default=("", "", 0))
    if state:
        if state.startswith("ok") or state in ("landed", "land-ready"):
            if any(ctx.exists(b) for b in brs) or no_code or any(_report_only(r["id"], r["text"]) for r in mrecs):
                return "replaced-waiting", f"successor ok {state}"
            return "LOST", f"successor {state} but has no branch"
        if state.startswith(("start", "claimed", "offloaded")):
            return "replaced-waiting", f"successor live {state}"
        if state.startswith(("fail", "stopped", "dropped", "noop", "no_work", "skipped", "bad brief", "oom", "quota", "outage", "killed")):
            subs = [s for s in _succs(detail, "") if _brief_id(s) != raw] if state in ("dropped", "skipped") else []
            if subs and (r := best([_evaluate(ctx, s, origin, seen, no_code) for s in subs]))[0] != "LOST":
                return r
            return "LOST", f"successor {state} {detail}".strip()
    if have := [b for b in brs if ctx.exists(b)]:
        return "replaced-waiting", f"successor branch {have[0]} exists"
    if mrecs:
        return "LOST", f"successor {raw} has no branch"
    if any(j != origin and j in ctx.oks for j in _family(ctx.sidx, raw)):
        return ("replaced-waiting", "successor ran ok (no code)") if no_code else ("LOST", "successor ran ok but has no branch")
    return (
        ("operator", f"closed by hand: {raw} is a note, not a job id")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,80}", raw)
        else ("LOST", f"successor {raw} missing")
    )


def _judge(ctx, node, origin, seen, no_code):
    ref, _, sha = node.partition("@")
    if sha or ("/" in ref and not ref.startswith(("lane/", "held/", "refs/"))):
        return _judge_ref(ctx, node, ref, sha)
    raw = _brief_id(node)
    if _HEX.fullmatch(raw) and _sha_landed(raw, ctx.snaps, ctx.sha_memo):
        return "replaced-landed", f"{raw} on main"
    if raw in seen:
        return "LOST", "successor cycle"
    seen = seen | {raw}
    mrecs = [ctx.briefs[i] for i in _family(ctx.recidx, raw) if i != origin]
    brs = _branches_for(raw, mrecs)
    if any(_landed(b, ctx.snaps, ctx.cache, ctx.root, ctx.landed_memo) for b in brs):
        return "replaced-landed", f"successor {raw} landed"
    if drow := ctx.byraw.get(raw):
        return _judge_dropped(ctx, raw, origin, seen, no_code, drow)
    if live := [r for r in mrecs if r["place"] in ("queue", "taken", "queue-parked")]:
        return "replaced-waiting", f"successor {live[0]['id']} {live[0]['place']}"
    if any(b in ctx.ready for b in brs):
        return "replaced-waiting", "successor tested READY"
    return _judge_status(ctx, raw, origin, mrecs, brs, no_code, seen)


def _annotate_record(rec, briefs, bmap, recidx, dropidx, drop_ev, dr):
    br, reason, succ, raw = rec["branch"], rec["reason"], rec["successor"], rec["brief"]
    kind, target = dr.parse_why(reason)
    orig = [briefs[i] for i in _family(recidx, raw)] if raw else []
    src = source_record(raw, raw, bmap.get(base(raw), [])) or (orig[0] if orig else None)
    rep = _report_only(raw, src["text"] if src else "")
    times = [
        drop_ev[j][1]
        for j in _family(dropidx, raw)
        if j in drop_ev and (not reason or reason in drop_ev[j][0] or (drop_ev[j][0] and drop_ev[j][0] in reason))
    ]
    rec["time"] = max(times) if times else (src["mtime"] if src and src["place"] in ("done", "queue-parked", "queue-rejected") else 0)
    rec["report_only"] = rep
    return kind, target, src


def _initial_class(ctx, rec, kind, target):
    br, reason, succ, raw = rec["branch"], rec["reason"], rec["successor"], rec["brief"]
    if br and br != "-" and _landed(br, ctx.snaps, ctx.cache, ctx.root, ctx.landed_memo):
        return "landed", "branch on main"
    if kind == "landed" and target and _sha_landed(target, ctx.snaps, ctx.sha_memo):
        return "landed", f"{target} on main"
    if kind in ("operator", "void") or reason.strip().lower() == "void":
        return "operator", "explicit do-not-build"
    if (sha := _merged_sha(reason)) and _sha_landed(sha, ctx.snaps, ctx.sha_memo):
        return "replaced-landed", f"{sha} on main"
    via_shas = re.findall(r"(?i)\bvia\s+commits?\s+(" + _HEX.pattern + r")", reason or "")
    if _on_main_hit(reason) and not (via_shas and not any(_sha_landed(s, ctx.snaps, ctx.sha_memo) for s in via_shas)):
        return "replaced-landed", "drop reason says the work is on main"
    if (sha := _replacement_sha(reason) or _landed_via_sha(reason)) and _sha_landed(sha, ctx.snaps, ctx.sha_memo):
        return "replaced-landed", f"replacement {sha} on main"
    if _positive(_CLOSED_RESULT, reason):
        return "closed", "drop reason says nothing landable remains"
    subs = _succs(reason, succ) or sorted(i for i in _family(ctx.allidx, raw) if i != raw and _is_succ(i, raw))
    if subs:
        return best([_evaluate(ctx, s, raw, set(), rec["report_only"] or bool(_REVIEW.match(raw))) for s in subs])
    return (
        "LOST",
        f"landed:{target} not on main"
        if kind == "landed"
        else "rejected with no redo"
        if re.search(r"(?i)reject|declin|not land", reason)
        else "no successor",
    )


def _rejected_by_asker(dr, src, reason, raw, drop_ev):
    asker = dr.owner_part(src["header"].get("by")).removeprefix("ah_") if src else ""
    if not asker:
        return False
    ev = drop_ev.get(raw, ("",))[0]
    return ev.startswith(reason) and bool(re.search(rf"\tby=(?:ah_)?{re.escape(asker)}(?:\t|$)", ev))


def _adjust_class(ctx, rec, cls, detail, kind, src, drop_ev):
    br, reason, raw = rec["branch"], rec["reason"], rec["brief"]
    if cls == "outside":
        cls, rec["report"] = "closed", True
    elif cls == "LOST" and _GENERATED.match(reason):
        cls, rec["report"] = "LOST", True
    if cls == "LOST" and _REVIEW.match(raw):
        cls, detail = "closed", "review job: its product is a verdict"
    elif cls == "LOST" and not rec.get("report") and _VERDICT.match(reason) and (_NO_VALUE.search(reason) or not _open_work(br, raw, ctx.snaps, ctx.cache)):
        cls, detail = "closed", "nothing left to land: " + reason
    elif cls == "LOST" and kind == "rejected" and src and _rejected_by_asker(ctx.dr, src, reason, raw, drop_ev):
        cls, detail = "closed", "rejected by its own asker, who decides on a redo"
    return cls, detail


def _prune_cache(cache, snaps):
    valid = {f"{rp}\0{br}\0{tip}\0{msha}" for rp, (_main, msha, tips, _in) in snaps.items() for br, tip in tips.items()}
    for k in list(cache):
        if "\0".join(k.split("\0")[:4]) not in valid:
            cache.pop(k, None)


def classify_dropped(root=None, now=None, cache=None, conf=None, days=None):
    root = pathlib.Path(root or _HOOKS["ROOT"])
    now = time.time() if now is None else (now.timestamp() if hasattr(now, "timestamp") else float(now))
    days = CLASSIFY_DAYS if days is None else int(days)
    lp, dr = _HOOKS["lp"], _HOOKS["dr"]
    events = _load_events(root, days, now)
    briefs = read_briefs(root)
    bmap = by_base(briefs)
    conf = _load_conf(conf)
    snaps, folded, ready = _snaps(conf, briefs), _folded(root), _ready(root)
    tip_index = {}
    for rp, s in snaps.items():
        for nm in s[2]:
            tip_index.setdefault(nm, []).append(rp)
    idx = (set(tip_index), tip_index) if snaps else None
    global _IDX
    _IDX = idx
    try:
        with lp.ref_pass():
            last, oks = _status_summary(events)
            parsed, byraw = _read_dropped(root)
            recidx, allidx, sidx, dropidx = _index(briefs), _index(set(briefs) | set(last) | oks | set(byraw)), _index(set(last) | oks), _index(byraw)
            drop_ev = _drop_events(events)
            cache = {} if cache is None else cache
            lmemo = {}   # _landed per branch for this pass: rows, successors and refs share one snapshot scan
            _pooled(lambda b: _landed(b, snaps, cache, root, lmemo), sorted({r["branch"] for r in parsed} - {"", "-"}))   # the costly rows, answered into cache
            all_tips = set().union(*(x[2] for x in snaps.values())) if snaps else set()
            exists = functools.lru_cache(maxsize=None)(lambda b: _exists(b, snaps, root))
            ctx = _Ctx(root, lp, dr, briefs, last, oks, byraw, folded, recidx, allidx, sidx, snaps, cache, ready, all_tips, exists, lmemo)
            for rec in parsed:
                kind, target, src = _annotate_record(rec, briefs, bmap, recidx, dropidx, drop_ev, dr)
                cls, detail = _initial_class(ctx, rec, kind, target)
                rec["class"], rec["detail"] = _adjust_class(ctx, rec, cls, detail, kind, src, drop_ev)
            _prune_cache(cache, snaps)
    finally:
        _IDX = None
    cutoff = now - days * 86400
    return [r for r in parsed if not r.get("time") or r["time"] >= cutoff]

def best(results):
    for c in ("replaced-landed", "replaced-waiting", "operator", "outside"):
        if any(g == c for g, _ in results):
            return next((g, d) for g, d in results if g == c)
    return results[0] if results else ("LOST", "missing")


_VARIANT_B = re.compile(r"(?<=\d)-?b$")

def dropped_counts(rows):
    # One job can leave several rows (its branch, its brief, each fix/land/retry line with its own suffix, a "b" rerun): count the job once per class.
    return {k: len({_VARIANT_B.sub("", _redo_base(r.get("brief") or r.get("branch", ""))) for r in rows if r["class"] == k}) for k in CLASSES}


def render_dropped(rows, all_rows=False, actions=None):
    c = dropped_counts(rows)
    out = ["counts: " + ", ".join(f"{k} {c.get(k, 0)}" for k in CLASSES), ""]
    lost = [r for r in rows if r["class"] == "LOST"]
    if lost:
        out.append("LOST:")
        out += [f"{r['branch']}\t{r['reason']}\t{r['successor']}\t{r['detail']}{' (report only)' if r.get('report') else ''}" for r in lost]
    if all_rows:
        others = [r for r in rows if r["class"] != "LOST"]
        if others:
            out += ["", "all:"] + [f"{r['class']}\t{r['branch']}\t{r['reason']}\t{r['successor']}\t{r['detail']}" for r in others]
    if actions:
        out += ["", "## Requeue actions", ""] + [f"- {a}" for a in actions]
    return "\n".join(out) + "\n"


def row_record(row, briefs):
    bid = row.get("brief") or _brief_id(row.get("branch", ""))
    return briefs[bid] if bid in briefs else source_record(bid, bid, by_base(briefs).get(base(bid), []))

_REDO_SFX = re.compile(r"-(?:swarm|train|rs|fix|land)$")
_REPLACED = re.compile(r"\b(?:only|(?:superseded|replaced|covered)[- ]by|moved[- ]to|redone (?:as|in))[:\s]+([a-z0-9][\w./-]*)|([a-z0-9][\w./-]*)\s+(?:lands|landed|replaces|supersedes|covers)\b", re.I)
_REDO_LIVE = {"ok", "start", "sandbox", "box", "offloaded", "held", "landed", "land-ready", "split-done"}   # last STATUS word of work that can still land
def _redo_base(n):
    t = _brief_id(n)
    while (x := _CHAINX.sub("", _REDO_SFX.sub("", t))) != t: t = x
    return t
def _redo_exists(base, ids):
    p = re.compile(rf"^{re.escape(base)}-again\d*(?:-(?:cont|retry|rq\d*))*$"); return any(p.match(str(i)) for i in ids)
def _named_jobs(reason, successor, base, pool):
    """Pool ids the reason or successor names as the replacement; a reviewer, a conflict or this row's own base is not one."""
    n = {}
    for i in (x for x in pool if not str(x).startswith("rv-")):
        for k in {i, _brief_id(i), _redo_base(i)}:
            if k: n.setdefault(k, []).append(i)
    toks = [*_succs(reason, successor), *((m.group(1) or m.group(2)).strip("./-") for m in _REPLACED.finditer(reason or ""))]
    out = []
    for tok in map(_branch_name, toks):
        for k in (tok, _brief_id(tok), _redo_base(tok)):
            for i in n.get(k, ()):
                if _redo_base(i) != base and i not in out: out.append(i)
    return out
def build_redo(row, rec, taken_ids, briefs=None, root=None, status_rows=None):
    base_id = _redo_base(row.get("brief") or row.get("branch", "")) or "redo"
    if briefs is None and root is not None:
        briefs = {i: r for i, r in read_briefs(root).items() if r["place"] in ("queue", "taken", "done", "queue-merged")}
    pool = set(taken_ids or ()) | set((briefs or {}).keys())
    if _redo_exists(base_id, pool): return None
    named = _named_jobs(row.get("reason", ""), row.get("successor", ""), base_id, pool)
    if named:
        if status_rows is None and root is not None:
            try: status_rows = _HOOKS["history"].latest_rows_all(root, 0)
            except Exception: status_rows = {}
        def alive(i):
            place = ((briefs or {}).get(i) or {}).get("place")
            if place in ("queue", "taken", "queue-parked"): return True
            state = " ".join(((status_rows or {}).get(i) or [])[3:4]).split()   # unknown or ended without work: a spare redo beats lost work
            return state[0] in _REDO_LIVE if state else place == "queue-merged"
        if any(alive(i) for i in named): return None
    tid, n = fit_id("", base_id, "-again"), 2
    while tid in pool:
        tid = fit_id("", base_id, f"-again{n}"); n += 1
    reason, detail = re.sub(r"\s+", " ", row.get("reason", ""))[:300], re.sub(r"\s+", " ", row.get("detail", ""))[:160]
    note = (
        f"Redo after drop (LOST): branch {row.get('branch', '-')} was dropped ({reason})"
        + (f"; successor {detail}" if detail else "")
        + ". Quote the reject reason and redo the task."
    )
    text = re.sub(r"(?m)^(?:Drop audit|Redo after drop).*\n?", "", normalize_header_order(repair_legacy(rec["text"])))
    return tid, text.rstrip("\n") + "\n" + note + "\n"
