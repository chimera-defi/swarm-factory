"""Queue groom: drop dead briefs, dedupe, batch rb-* per repo, merge fill-kind sweeps, park stale chains, bump rbb priority.
Run from ops_loop after restack or `swarm groom [--dry-run]`; idempotent and safe under live queue moves."""
import logging

import hashlib, os, pathlib, re, sqlite3, statistics, time
from swarm.core import brief as _cbrief
from swarm.core import config, history, reviews, settings
from swarm.core.paths import CHAIN, ROOT, fit_id, id_name
from swarm.core.landing import proof as lp
from swarm.core.landing import restack
from swarm.core.landing import state as lstate
from swarm.core.landing.batch import (  # noqa: F401 (tests reach the bundling helpers through this module)
    CARRY, FILL_KINDS, _add, _dup_add, _fold, _group_key, _is_owner, _merged_text, _mtime, _owner_full, _owner_value, _prio,
    _publish, _restore, _rewrite, _small_chunks, chunks, overlap_parts, ready_names, rbb_text, record_dropped_rb, rv_chunks, unmerge)

_HOOKS = {}   # {swarm, run, fill, telemetry, reap}: the old modules this package may not import, wired by ops_loop

GROUPS = {"bugs": ["hunt", "audit", "sec", "edge"], "tests": ["gaps", "cover"], "clean": ["slim", "lint", "docs", "docs2", "perf"]}
K2G = {k: g for g, ks in GROUPS.items() for k in ks}
RB_STOCK = re.compile(
    r"(?:(?:rebase on fresh main: )?resolve conflicts of \S+ onto \S+, keep both intents, (?:keep both intents, )?run the repo's tests"
    r"|On your worktree rebase \S+ onto (?:fresh main \([^)]*\)|[^\s()]+?)\."
    r"(?: (?:Resolve every conflict keeping|It was refused stale-base \(.*\)\. Keep) both sides' intent, run the repo's tests and commit on your branch so the result sits on your own HEAD\. Do not force-push or reset --hard\.)?"
    r"|Last line: REPORT: sha, files resolved, test result\.)"
)
DEFAULTS = {k: settings.SETTINGS["groom." + k][0] for k in ("batch_n", "park_hours", "park_pri", "park_depth", "auto")}
RB_RE = re.compile(r"(?:resolve conflicts of|rebase on fresh main: resolve conflicts of) (\S+) onto (\S+)")
RBB_LINE = re.compile(r"^\d+\.\s+(\S+) onto (\S+)\s*$")
RV_LAND_RE = re.compile(r"Review commit [0-9a-f]{6,40} on main\b")


def groom_conf(conf=None):
    base = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    if conf is None:
        try:
            r = config.load()
            conf = r.get("groom", {}) if isinstance(r, dict) else {}
        except (Exception, SystemExit):
            conf = {}
    if isinstance(conf, dict):
        base.update({k: v for k, v in conf.items() if k in base and v is not None})
    return base


def _swarm(root):
    return _HOOKS["swarm"](root)


def _run(root):
    return _HOOKS["run"](root)


def _reap(root, cwd, branches, dry=False):
    """Remove clean idle worktrees of dropped/merged branches right away (reuse ops_loop tidy helpers)."""
    if dry or not branches or not cwd:
        return
    try:
        _HOOKS["reap"](root, cwd, branches)
    except Exception as exc: logging.getLogger(__name__).debug("reap hook failed: %s", type(exc).__name__)


def _skip(p, now, sw, rm, touched=None, rv=False):
    try:
        if touched is not None and p.name in touched:
            return False
        if now - p.stat().st_mtime < 5:
            return True
        text = p.read_text(errors="replace")
    except OSError:
        return True
    if p.stem.startswith(("rv-", "rv2-", "res-", "resb-", "hamster-rv")):
        if not rv or p.stem.startswith(("rv2-", "rv-land-", "rvb-", "res-", "resb-", "hamster-rv")):
            return True
    h, _ = _cbrief.parse_headers(text)
    if h.get("lane", "any") != "any" or h.get("after"):
        return True
    return _prio(p, rm) >= 9 or _is_owner(p.stem)


def _branch_tip(cwd, branch):
    ref = lp.lane_ref(cwd, branch)
    return lp._rev(cwd, ref) if ref else ""


def _succ_tid(branch):
    return re.sub(r"-(?:swarm|train|rs)$", "", branch.removeprefix("lane/"))


def _successor_branch(cwd, branch):
    """A resolver/successor ref that carries lane/<tid>-swarm's work when the original ref is gone."""
    if not branch.startswith("lane/") or not branch.endswith("-swarm"):
        return ""
    tid, repo, refs = branch[len("lane/") : -len("-swarm")], id_name(pathlib.Path(str(cwd)).name), lp.lane_tips(cwd)
    ct = lstate.norm_tid(tid)
    cands = [f"lane/{tid}-rs", f"lane/rb-{repo}-{tid}-swarm", f"lane/rb-{tid}-swarm", f"lane/rb-{repo}-{tid}-rs", f"lane/res-{tid}-swarm"]
    if ct != tid:
        cands += [f"lane/{ct}-rs", f"lane/rb-{repo}-{ct}-swarm", f"lane/rb-{ct}-swarm", f"lane/rb-{repo}-{ct}-rs", f"lane/res-{ct}-swarm"]
    cands += sorted(b for b in refs if re.fullmatch(rf"lane/res-(?:{re.escape(tid)}|{re.escape(ct)})-\d+-(swarm|rs)", b))
    return next((b for b in dict.fromkeys(cands) if b in refs), "")


def _dead_state(cwd, branch, main, root=None, rejected=()):
    """(state, detail): landed:<sha>, a superseding successor and a rejected result are the only dead outcomes.

    A missing branch with no proof or successor is 'missing' so the caller leaves its brief
    queued and reports one OPS_EXCEPTIONS line.  A branch ahead of main, or an empty tip
    merely contained in main, is not dead.
    """
    if branch in rejected:
        return "rejected", rejected[branch]
    if lstate.git_output(cwd, "rev-parse", "--git-dir", timeout=30)[0] != 0:
        return None, ""
    if tip := _branch_tip(cwd, branch):
        return ("landed", tip) if lp.landed_proof(cwd, branch, main, status_file=history.status_file(root or ROOT))[0] else (None, "")
    succ = _successor_branch(cwd, branch)
    return ("superseded", succ) if succ else ("missing", "")


def _dead_why(state, detail):
    return detail if state == "rejected" else f"landed:{detail}" if state == "landed" else f"superseded-by:{_succ_tid(detail)}"


def _rbb_branches(text):
    return [(m[1], m[2]) for l in text.splitlines() if (m := RBB_LINE.match(l))]


def _source_text(root, merged_dir, stem):
    return lstate.brief_text(root, stem, dirs=(pathlib.Path(merged_dir).name, "queue", "taken", "done", "queue-parked"))


def _rb_owner(root, merged_dir, stem, branch):
    text = _source_text(root, merged_dir, stem)
    if by := history.by_value(text):
        return history.owner_part(by)
    tid = branch.removeprefix("lane/").removesuffix("-swarm")
    owner = history.brief_owner(tid, _source_text(root, merged_dir, tid))
    return owner if owner != "unknown" else history.brief_owner(stem, text)


def _text(p):
    try:
        return p.read_text(errors="replace")
    except OSError:
        return None


def _rv_files(repo_dir, commit, stem):
    """(changed files, merge-base, tip) of the branch/commit a queued rv- review covers, or (set(), '', '')."""
    if not repo_dir or not os.path.isdir(repo_dir): return set(), "", ""
    try: main = restack.default_branch(repo_dir) or "main"
    except Exception: main = "main"
    raw = (commit or "").strip()
    if not raw and (m := re.match(r"rv-(.+)$", stem or "")):
        tid = re.sub(r"(?:-cont|-retry|-rq|-nodiff)+$", "", m[1])
        for cand in (f"lane/{tid}-swarm", tid, f"lane/{tid}"):
            raw = lp.lane_ref(repo_dir, cand) or ""
            if raw:
                break
    tip = lstate.git_text(repo_dir, "rev-parse", "--verify", "--quiet", f"{raw}^{{commit}}") if raw else ""
    if not tip: return set(), "", ""
    base = lstate.git_text(repo_dir, "merge-base", main, tip) or lstate.git_text(repo_dir, "rev-parse", "--verify", "--quiet", f"{main}^{{commit}}") or tip
    rc, out = lstate.git_output(repo_dir, "diff", "--no-renames", "--name-only", f"{base}...{tip}")
    return ({f for f in out.splitlines() if f} if rc == 0 else set()), base, tip


def _rbb_replaced(text, items):
    """An rbb brief with its branch lines replaced by `items`."""
    lines = text.splitlines()
    at = next(i for i, l in enumerate(lines) if RBB_LINE.match(l))
    new = [f"{i}. {b} onto {m}" for i, (b, m) in enumerate(items, 1)]
    return "\n".join(lines[:at] + new + [l for l in lines[at:] if not RBB_LINE.match(l)]) + "\n"


def _auto(conf, name, extra=()):
    a = conf.get("auto", [])
    if a is True:
        return True
    if isinstance(a, str):
        a = [a]
    return isinstance(a, (list, tuple, set)) and bool(set(map(str, a)) & {name, "all", *extra})


def _median_dur(root, ids):
    vals = []
    if (db := _HOOKS["telemetry"].db_path(root)).exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                vals = [r[0] for r in con.execute(f"SELECT dur_s FROM jobs WHERE dur_s IS NOT NULL AND job IN ({','.join('?' for _ in ids)})", list(ids))]
            finally:
                con.close()
        except sqlite3.Error:
            pass
    if not vals:
        try:
            for r in history.rows(history.status_file(root)):
                if r.job_id in ids:
                    vals += [float(m[1]) for c in r.cells[3:] if (m := re.fullmatch(r"(\d+(?:\.\d+)?)s", c))][:1]
        except OSError:
            pass
    return statistics.median(vals) if vals else None


def _min_briefmax(conf, lanes):
    if not isinstance(lanes, dict) or not lanes:
        return 0
    build = (conf.get("kinds") or {}).get("build") if isinstance(conf, dict) else None
    lims = []
    for n in [n for n in (build or lanes) if n in lanes and (lanes[n].get("cap", 0) or 0) > 0]:
        try:
            v = int(settings.lane(lanes[n], "brief_max"))
        except (TypeError, ValueError):
            v = 0
        if v:
            lims.append(v)
    return min(lims) if lims else 0


def _stuck_cleanup(root, dry, status):
    if not (path := root / "STUCK.md").exists():
        return []
    keep, cleared = [], []
    for line in path.read_text(errors="replace").splitlines():
        tid = m[1] if (m := re.search(r"`([^`]+)`", line)) else ""
        text = _source_text(root, root / "queue-merged", tid)
        cwd = text.split("cwd:", 1)[1].splitlines()[0].strip() if "cwd:" in text else ""
        base = CHAIN.sub("", tid)
        landed = bool(cwd) and lp.landed_proof(cwd, f"lane/{base}-swarm", restack.default_branch(cwd), status_file=history.status_file(root))[0]
        stuck_at = max((i for i, c in enumerate(status) if len(c) > 3 and c[2] == tid and c[3] == "stuck"), default=-1)
        redone = any(
            i > stuck_at
            and len(c) > 3
            and (history.report_outcome(c) == "ok" or c[3] in ("dropped", "closed"))
            and CHAIN.sub("", c[2]) == base
            and (stuck_at >= 0 or c[2] == tid)
            for i, c in enumerate(status)
        )
        (cleared if landed or redone else keep).append(tid if landed or redone else line)
    if cleared and not dry:
        tmp = path.with_name(".STUCK.md.tmp")
        tmp.write_text("\n".join(keep) + ("\n" if keep else ""))
        tmp.replace(path)
    return cleared


def _stamp(now=None):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now))


def _skip_reason(root, rm, tid, cwd, body, commit=""):
    old = (rm.ROOT, rm.QUEUE, rm.TAKEN, rm.DONE)
    rm.ROOT, rm.QUEUE, rm.TAKEN, rm.DONE = root, root / "queue", root / "taken", root / "done"
    try:
        return rm.skip_reason(tid, cwd, body, commit=commit)
    finally:
        rm.ROOT, rm.QUEUE, rm.TAKEN, rm.DONE = old


def _rbb_read(p):
    t = _text(p)
    if t is None:
        return None
    h, _ = _cbrief.parse_headers(t)
    return t, h, _rbb_branches(t)


def _rbb_scan(s):
    root, q = s.root, s.q
    in_batch, taken_b, owner_of, rbb_info = set(), set(), {}, []
    for p in sorted(q.glob("rbb-*.md")):
        got = _rbb_read(p)
        if not got:
            continue
        text, h, brs = got
        cwd = h.get("cwd", "")
        for b, _m in brs:
            in_batch.add((cwd, b))
            owner_of.setdefault((cwd, b), p.stem)
        if brs and h.get("lane", "any") == "any":
            rbb_info.append((p, cwd, text, brs, _prio(p, s.rm), _mtime(p), _skip(p, s.now, s.sw, s.rm, s.touched)))
    for p in sorted((root / "taken").glob("rbb-*.md")):
        got = _rbb_read(p)
        if got:
            for b, _m in got[2]:
                cwd = got[1].get("cwd", "")
                taken_b.add((cwd, b))
                owner_of[(cwd, b)] = p.stem
    for p in sorted((root / "taken").glob("rb-*.md")):
        if p.name.startswith("rbb-"):
            continue
        t = _text(p)
        if t is None:
            continue
        h, _ = _cbrief.parse_headers(t)
        m = RB_RE.search(t)
        if m:
            cwd = h.get("cwd", "")
            taken_b.add((cwd, m[1]))
            owner_of[(cwd, m[1])] = p.stem
    return in_batch, taken_b, owner_of, rbb_info


def _rbb_winners(rbb_info):
    winner = {}
    for p, cwd, _t, brs, pri, mt, _sk in rbb_info:
        for b, _m in dict.fromkeys(brs):
            cur = winner.get((cwd, b))
            if cur is None or (-pri, mt, p.name) < (-cur[1], cur[2], cur[3]):
                winner[(cwd, b)] = (p, pri, mt, p.name)
    return winner


def _rbb_prune(s, rbb_info, winner, dry):
    for p, cwd, text, brs, _pri, _mt, skip in rbb_info:
        keep = [(b, m) for b, m in dict.fromkeys(brs) if winner.get((cwd, b), (None,))[0] is p]
        if len(keep) == len(brs) or skip:
            continue
        if not keep:
            reasons = {b: f"dup-of:{w.stem}" for b, _m in brs if (w := winner.get((cwd, b), (None,))[0]) is not None}
            if reasons:
                s.drop_brief(p, f"dup-of:{sorted(w.rsplit('dup-of:', 1)[1] for w in reasons.values())[0]}", reasons=reasons)
            continue
        if not dry and not _rewrite(p, _rbb_replaced(text, keep)):
            continue
        if not dry:
            s.touched.add(p.name)
        s.row("rbb-prune", p.stem, f"{len(brs) - len(keep)} duplicate branches removed dup-of:rbb")


def _rbb_collect_rb(s, in_batch, taken_b, owner_of):
    by = {}
    for p in sorted(s.q.glob("rb-*.md")):
        if p.name.startswith("rbb-") or _skip(p, s.now, s.sw, s.rm, s.touched):
            continue
        t = _text(p)
        if t is None:
            continue
        h, rest = _cbrief.parse_headers(t)
        m = RB_RE.search(t)
        if not h.get("cwd") or not m:
            continue
        if set(h) - (CARRY - {"tier", "paths", "parallel"}) or not all(RB_STOCK.fullmatch(l) for l in rest.splitlines() if l.strip()):
            continue
        b, main = m[1], m[2].rstrip(",.")
        cwd = h["cwd"]
        if (cwd, b) in in_batch or (cwd, b) in taken_b:
            owner = owner_of.get((cwd, b)) or "rbb"
            s.dup_move(p, owner, f"branch already in rbb/taken dup-of:{owner}")
            continue
        by.setdefault(cwd, []).append((p, b, main))
    return by


def _rbb_config(sw):
    cfg = {}
    try:
        cfg = sw.load()
        cfg = cfg if isinstance(cfg, dict) else {}
    except Exception as exc: logging.getLogger(__name__).debug("routing load failed: %s", type(exc).__name__)
    lanes = cfg.get("lanes", {}) if isinstance(cfg.get("lanes"), dict) else {}
    try:
        limit_s = float((cfg.get("schedule") or {}).get("limit_s", 3600))
    except Exception:
        limit_s = 3600.0
    return limit_s, _min_briefmax(cfg, lanes)


def _rbb_batches(s, by):
    root, merged = s.root, s.merged
    batches = []
    for cwd, items in sorted(by.items()):
        reps = {}
        for it in sorted(items, key=lambda x: (-_prio(x[0], s.rm), _mtime(x[0]), x[0].name)):
            if it[1] in reps:
                owner = reps[it[1]][0].stem
                s.dup_move(it[0], owner, f"duplicate rb branch dup-of:{owner}")
            else:
                reps[it[1]] = it
        split = {}
        for it in sorted(reps.values(), key=lambda x: x[1]):
            split.setdefault((_prio(it[0], s.rm), _rb_owner(root, merged, it[0].stem, it[1])), []).append(it)
        batches += [(cwd, pri, group) for (pri, _), group in sorted(split.items())]
    return batches


def _batch_review(items):
    for f, _b, _m in items:
        try:
            h, _ = _cbrief.parse_headers(f.read_text(errors="replace"))
        except OSError:
            continue
        if h.get("review", "").strip().lower() == "owner":
            return "owner"
    return "none"


def _rbb_chunk_n(s, cwd, items, limit_s, min_bm):
    n = max(2, int(s.conf.get("batch_n", 6) or 6))
    med = _median_dur(s.root, [x[0].stem for x in items])
    if med and med > 0:
        while n >= 2 and med * n >= limit_s:
            n -= 1
    if n < 2:
        return n, med
    while n >= 2:
        cs = chunks(items, n, bool(med))
        if cs and all(
            (not min_bm or len(rbb_text(cwd, [(b, m) for _, b, m in c], [f.stem for f, _, _ in c], _batch_review(c)).encode()) <= min_bm)
            and not (med and med * len(c) >= limit_s)
            for c in cs
        ):
            break
        n -= 1
    return n, med


def _rbb_batch_id(cwd, brs):
    repo = id_name(pathlib.Path(cwd).name)
    return fit_id("rbb-", f"{repo}-{hashlib.sha1(','.join(sorted(b for b, _ in brs)).encode()).hexdigest()[:6]}")


def _rbb_process(s, cwd, pri, items, dry, limit_s, min_bm):
    root, merged = s.root, s.merged
    n, med = _rbb_chunk_n(s, cwd, items, limit_s, min_bm)
    if n < 2:
        return
    for c in chunks(items, n, bool(med)):
        if len(c) < 2:
            continue
        brs = [(b, m) for _, b, m in c]
        bid = _rbb_batch_id(cwd, brs)
        if dry:
            s.rb_b += 1
            s.rb_m += len(c)
            s.made += 1
            s.removed += len(c)
            s.row("rb-batch", bid, f"{len(c)} branches from {', '.join(x[0].stem for x in c)} superseded-by:{bid}")
            continue
        review = _batch_review(c)
        moved = []
        for f, b, m in c:
            try:
                f.rename(merged / f.name)
                moved.append((f.stem, b, m))
            except OSError:
                pass
        if len(moved) < 2:
            _restore(root, [x for x, _, _ in moved], merged)
            continue
        brs = [(b, m) for _, b, m in moved]
        bid = _rbb_batch_id(cwd, brs)
        if s.has(bid, ("queue", "taken", "done")):
            _restore(root, [x for x, _, _ in moved], merged)
            continue
        body = history.with_by(
            rbb_text(cwd, brs, [x for x, _, _ in moved], review), f"consolidate:{_owner_value([_rb_owner(root, merged, x, b) for x, b, _ in moved])}"
        )
        body = body.replace("lane: any\n", f"lane: any\npri: {pri}\n", 1)
        if not _publish(root, merged, bid, body, [x for x, _, _ in moved], s.sw):
            continue
        s.touched.add(bid + ".md")
        s.rb_b += 1
        s.rb_m += len(moved)
        s.made += 1
        s.removed += len(moved)
        s.row("rb-batch", bid, f"{len(moved)} branches from {', '.join(x for x, _, _ in moved)} superseded-by:{bid}")


class _Groom:
    def __init__(self, root, dry, conf, now, flag, sw, rm):
        self.root, self.dry, self.conf, self.now, self.flag, self.sw, self.rm = root, dry, conf, now, flag, sw, rm
        self.q, self.merged = root / "queue", root / "queue-merged"
        self.q.mkdir(exist_ok=True)
        self.merged.mkdir(exist_ok=True)
        self.rows, self.touched, self.missing = [], set(), []
        self.dropped = self.dup = self.rb_m = self.rb_b = self.parked = self.made = self.removed = 0
        self.before = len(list(self.q.glob("*.md")))

    def row(self, action, tid, detail=""):
        self.rows.append((action, tid, detail))

    def has(self, bid, dirs=("queue", "taken", "done", "queue-merged")):
        return any((self.root / d / f"{bid}.md").exists() for d in dirs)

    def dup_move(self, p, owner, why):
        if not self.dry:
            try:
                p.rename(self.merged / p.name)
            except OSError:
                return False
            _dup_add(self.merged, owner, p.stem)
        self.dup += 1
        self.removed += 1
        self.row("dup", p.stem, why)
        return True

    def drop_brief(self, p, why, reap=(), reasons=None):
        try:
            text = p.read_text(errors="replace")
        except OSError:
            text = ""
        h, _ = _cbrief.parse_headers(text) if text else ({}, "")
        cwd = h.get("cwd", "")
        brs = {f"lane/{p.stem}-swarm", *[str(b) for b in reap if b]}
        if h.get("branch"):
            brs.add(h["branch"])
        ok, err, kind, target = history.validate_why(why, cwd or ".", [f"lane/{p.stem}-swarm", h.get("branch", ""), h.get("commit", "")])
        if not ok:
            self.row("keep", p.stem, "drop refused: " + err)
            if self.flag:
                self.flag(f"groom refused unstructured drop of {p.stem}: {err}")
            return
        if not self.dry:
            d = self.root / "done"
            d.mkdir(exist_ok=True)
            dst = d / p.name
            if dst.exists():
                dst = d / f"{p.stem}.dropped-{int(self.now)}.md"
            try:
                p.rename(dst)
            except OSError:
                return
            history.append(history.status_file(self.root), _stamp(self.now), p.stem, "-", "dropped", why)
            if p.stem.startswith(("rb-", "rbb-")) and kind in ("landed", "superseded-by", "carried-by"):
                tips = {br: _branch_tip(cwd, br) or _branch_tip(cwd, "refs/swarm-rebased/" + _succ_tid(br)) or (target if kind == "landed" else "") for br in brs}
                record_dropped_rb(self.root, lp.repo_key(cwd), tips)
            reasons = reasons or {}
            for br in sorted(brs):
                history.append_dropped(self.root, [br], reasons.get(br, why))
            _reap(self.root, cwd, brs, self.dry)
        self.dropped += 1
        self.row("drop", p.stem, why + history.ahead_note(history.ahead_counts(cwd, sorted(brs))))

    def tid_landed_why(self, cwd, tid):
        state, detail = _dead_state(cwd, f"lane/{tid}-swarm", restack.default_branch(cwd), root=self.root)
        return _dead_why(state, detail) if state == "landed" else ""

    def continuation_successor(self, tid):
        rx = re.compile(re.escape(tid) + r"(?:-cont|-retry|-rq)+$")
        for d in ("queue", "taken", "done"):
            for f in sorted((self.root / d).glob("*.md")) if (self.root / d).is_dir() else []:
                if rx.fullmatch(f.stem):
                    return f.stem
        return ""

    def dead(self):
        rejected = history.rejected_branches(self.root)
        for p in sorted(self.q.glob("*.md")):
            if _skip(p, self.now, self.sw, self.rm, self.touched):
                continue
            text = _text(p)
            if text is None:
                continue
            h, body = _cbrief.parse_headers(text)
            cwd, tid = h.get("cwd", ""), p.stem
            if tid.startswith("rb-") and not tid.startswith("rbb-") and (m := RB_RE.search(text)):
                state, detail = _dead_state(cwd, m[1], m[2].rstrip(",."), root=self.root, rejected=rejected)
                if state in ("landed", "rejected"):
                    self.drop_brief(p, _dead_why(state, detail), reap=[m[1]])
                    continue
                if state == "superseded":
                    self.drop_brief(p, _dead_why(state, detail), reap=[m[1], detail])
                    continue
                if state == "missing":
                    self.missing.append(m[1])
                    continue
            elif tid.startswith("rbb-"):
                brs = _rbb_branches(text)
                if brs:
                    states = [(b, m, *_dead_state(cwd, b, m, root=self.root, rejected=rejected)) for b, m in brs]
                    dead = [(b, st, d) for b, _m, st, d in states if st in ("landed", "superseded", "rejected")]
                    self.missing.extend(b for b, _m, st, _d in states if st == "missing")
                    alive = [(b, m) for b, m in brs if not any(b == db for db, _s, _d in dead)]
                    if dead:
                        _reap(self.root, cwd, [b for b, _s, _d in dead] + [d for _b, st, d in dead if st == "superseded" and d], self.dry)
                    if not alive:
                        reasons = {b: _dead_why(st, d) for b, st, d in dead}
                        self.drop_brief(p, reasons[dead[0][0]], reap=[b for b, _, _ in dead], reasons=reasons)
                        continue
                    if len(alive) != len(brs) and not self.dry and _rewrite(p, _rbb_replaced(text, alive)):
                        self.touched.add(p.name)
            why = _skip_reason(self.root, self.rm, tid, cwd, body, h.get("commit", ""))
            if why and why.startswith("branch already landed"):
                if structured := self.tid_landed_why(cwd, tid):
                    self.drop_brief(p, structured)
            elif why and why.startswith("superseded by") and (succ := self.continuation_successor(tid)):
                self.drop_brief(p, f"superseded-by:{succ}")

    def dedupe(self):
        groups, taken_keys, taken_names = {}, set(), {}
        for p in sorted((self.root / "taken").glob("*.md")):
            try:
                h2, b2 = _cbrief.parse_headers(p.read_text(errors="replace"))
                k2 = reviews.job_key(h2, b2)
                taken_keys.add(k2)
                taken_names[k2] = p.stem
            except OSError:
                pass
        for p in sorted(self.q.glob("*.md")):
            if _skip(p, self.now, self.sw, self.rm, self.touched):
                continue
            try:
                h2, b2 = _cbrief.parse_headers(p.read_text(errors="replace"))
            except OSError:
                continue
            groups.setdefault(reviews.job_key(h2, b2), []).append(p)
        for key, ps in groups.items():
            ps.sort(key=lambda f: (-_prio(f, self.rm), _mtime(f), f.name))
            losers = ps if key in taken_keys else ps[1:]
            winner_id = taken_names.get(key) or (ps[0].stem if ps else "winner")
            for p in losers:
                self.dup_move(p, winner_id, f"same task dup-of:{winner_id}")
        self.removed = self.dup

    def small(self):
        small, allowed = {}, {"cwd", "lane", "by", "pri", "priority", "tier", "paths", "review", "model"}
        operational = ("rb-", "rbb-", "res-", "resb-", "rv", "merged-sw-", "merged-file-", "rvb-", "split-", "probe-", "prep-land", "bundle-")
        for p in sorted(self.q.glob("*.md")):
            if p.name in self.touched or self.now - _mtime(p) < 5 or p.stem.startswith(operational):
                continue
            try:
                text = p.read_text(errors="replace")
                h, body = _cbrief.parse_headers(text)
            except OSError:
                continue
            if (
                h.get("lane", "any") != "any"
                or set(h) - allowed
                or _prio(p, self.rm) >= 9
                or len(text.encode()) > 4000
                or p.stem.split("-", 1)[0] in FILL_KINDS
                or _HOOKS["telemetry"].brief_type(p.stem, text) == "review"
            ):
                continue
            if _branch_tip(h.get("cwd", ""), f"lane/{p.stem}-swarm"):
                continue
            small.setdefault(
                (os.path.realpath(h.get("cwd", "") or "."), h.get("tier", "1"), h.get("review", ""), _owner_full(p.stem, text, body), _prio(p, self.rm), h.get("model", "")), []
            ).append((p, text, h, body))
        for _key, items in sorted(small.items()):
            items.sort(key=lambda x: (-_prio(x[0], self.rm), _mtime(x[0]), x[0].name))
            for c in _small_chunks(items, self.sw):
                ids = [p.stem for p, _t, _h, _b in c]
                bid = fit_id("merged-sw-", f"{id_name(pathlib.Path(c[0][2].get('cwd', '')).name)}-{hashlib.sha1(','.join(sorted(ids)).encode()).hexdigest()[:6]}")
                if self.has(bid):
                    continue
                if self.dry:
                    self.made += 1
                    self.removed += len(c)
                    self.row("small-batch", bid, f"{len(c)} briefs: {', '.join(ids)} superseded-by:{bid}")
                    continue
                moved = []
                for p, *rest in c:
                    try:
                        p.rename(self.merged / p.name)
                        moved.append((self.merged / p.name, *rest))
                    except OSError:
                        pass
                ids = [x[0].stem for x in moved]
                if len(moved) < 2:
                    _restore(self.root, ids, self.merged)
                    continue
                if not _publish(self.root, self.merged, bid, _merged_text(c[0][2].get("cwd", ""), moved, self.rm), ids, self.sw):
                    continue
                self.touched.add(bid + ".md")
                self.made += 1
                self.removed += len(moved)
                self.row("small-batch", bid, f"{len(moved)} briefs: {', '.join(ids)} superseded-by:{bid}")

    def rbb(self):
        s = self
        in_batch, taken_b, owner_of, rbb_info = _rbb_scan(s)
        winner = _rbb_winners(rbb_info)
        _rbb_prune(s, rbb_info, winner, s.dry)
        in_batch = set(winner) | in_batch
        by = _rbb_collect_rb(s, in_batch, taken_b, owner_of)
        limit_s, min_bm = _rbb_config(s.sw)
        batches = _rbb_batches(s, by)
        for cwd, pri, items in batches:
            if len(items) < 2:
                continue
            _rbb_process(s, cwd, pri, items, s.dry, limit_s, min_bm)

    def merge_batch(self, tag, bid, paths, cap=12000, body=None):
        if self.has(bid):
            return
        if body is None:
            ids = _fold(self.root, self.merged, bid, paths, self.sw, self.rm, self.dry, cap)
        elif cap and len(body.encode()) > cap:
            ids = []
        elif self.dry:
            ids = [p.stem for p in paths]
        else:
            moved = []
            for p in paths:
                try:
                    p.rename(self.merged / p.name)
                    moved.append(p)
                except OSError:
                    pass
            ids = [p.stem for p in moved]
            if len(ids) != len(paths) or len(ids) < 2 or not _publish(self.root, self.merged, bid, body, ids, self.sw):
                _restore(self.root, ids, self.merged)
                ids = []
        members = ", ".join(ids) if ids else ", ".join(p.stem for p in paths)
        self.row(tag, bid, f"{'dry: would merge' if self.dry else 'merged' if ids else 'fold refused'} {members} superseded-by:{bid}")
        if ids:
            self.touched.add(bid + ".md")
            self.made += 1
            self.removed += len(ids)

    def _private(self, p, text, h, body):
        if h.get("privacy", "").strip().lower() == "private": return True
        try:
            if self.rm.routing.privacy_scan(text): return True
        except Exception:
            return True
        try: return bool(self.rm.brief_private(body, h, p.stem))
        except Exception: return False

    def file_merge(self):
        by_key = {}
        for p in sorted(self.q.glob("*.md")):
            if p.stem.partition("-")[0] not in FILL_KINDS or _skip(p, self.now, self.sw, self.rm, self.touched):
                continue
            text = _text(p)
            if text is None:
                continue
            h, body = _cbrief.parse_headers(text)
            if not h.get("cwd") or self._private(p, text, h, body):
                continue
            try:
                files = self.rm.write_files(h, body)
            except Exception:
                files = set()
            if not files:
                continue
            try:
                repo = lp.repo_key(h.get("cwd", ""))
            except Exception:
                repo = h.get("cwd", "")
            key = (repo, _group_key(h, body, p.stem, _prio(p, self.rm)))
            by_key.setdefault(key, []).append((p, h, files))
        n = max(2, int(self.conf.get("batch_n", 6) or 6))
        auto = _auto(self.conf, "file", ("file-merge", "file-batch"))
        for (repo, _key), items in sorted(by_key.items()):
            if len(items) < 2:
                continue
            for group in overlap_parts(items, lambda it: it[2]):
                if len(group) < 2:
                    continue
                group.sort(key=lambda x: (-_prio(x[0], self.rm), _mtime(x[0]), x[0].name))
                for c in chunks(group, n):
                    if len(c) < 2:
                        continue
                    ps = [x[0] for x in c]
                    bid = self.new_id("merged-file", c[0][1].get("cwd", ""), ps)
                    if self.dry or auto:
                        self.merge_batch("file-batch", bid, ps)
                    else:
                        self.row("file-batch", bid, f"pending auto: would merge {', '.join(p.stem for p in ps)} superseded-by:{bid}")

    def _rv_text(self, cwd, items):
        repo = next((h.get("repo") for _p, _t, h, _b, _f, _base, _tip in items if h.get("repo")), cwd)
        by = _owner_value([_owner_full(p.stem, text, body) for p, text, _h, body, *_ in items])
        pri = max(_prio(p, self.rm) for p, *_ in items)
        lane = settings.effective_lane(items[0][2].get("lane", "any")) if all(x[2].get("lane", "any") == items[0][2].get("lane", "any") for x in items) else "any"
        head = f"cwd: {cwd}\nlane: {lane}\npri: {pri}\nby: groom:{by}\nrepo: {repo}\n"
        intro = (f"Review {len(items)} branches in {repo}, one section each. Each section is an independent review; "
                 "end it with exactly: VERDICT <member-id>: land | fix | drop, one reason, and the commands you ran.\n")
        secs = []
        for i, (p, _text_, h, body, _files, base, tip) in enumerate(items, 1):
            b = re.sub(r"\.\.HEAD\b", f"..{tip}" if tip else "..HEAD", body)
            b = re.sub(r"(?i)VERDICT\s*:", f"VERDICT {p.stem}:", b)
            rng = f"{base[:7]}..{tip[:7]}" if base and tip else "HEAD"
            secs.append(f"\n## {i}. {p.stem} ({rng})\n" + (f"commit: {tip}\n" if tip else "") + b.strip() + "\n")
        return head + intro + "".join(secs)

    def rv_reviews(self):
        items = []
        for p in sorted(self.q.glob("rv-*.md")):
            if _skip(p, self.now, self.sw, self.rm, self.touched, rv=True):
                continue
            text = _text(p)
            if text is None:
                continue
            h, body = _cbrief.parse_headers(text)
            if not h.get("cwd") or self._private(p, text, h, body):
                continue
            repo_dir = h.get("repo") or h.get("cwd") or ""
            files, base, tip = _rv_files(repo_dir, h.get("commit", ""), p.stem)
            if not files:
                continue
            try: repo = lp.repo_key(repo_dir)
            except Exception: repo = repo_dir
            items.append((repo, (p, text, h, body, files, base, tip)))
        by_repo = {}
        for repo, it in items: by_repo.setdefault(repo, []).append(it)
        auto = _auto(self.conf, "file", ("rv", "rv-batch", "file-batch"))
        for repo, its in sorted(by_repo.items()):
            for group in overlap_parts(its, lambda x: x[4]) if len(its) >= 2 else ():
                if len(group) < 2: continue
                group.sort(key=lambda x: (-_prio(x[0], self.rm), _mtime(x[0]), x[0].name))
                for c in rv_chunks(group):
                    if len(c) < 2: continue
                    cwd = c[0][2].get("repo") or c[0][2].get("cwd") or ""
                    bid = self.new_id("rvb", cwd, [x[0] for x in c]); body = self._rv_text(cwd, c)
                    if self.dry or auto:
                        self.merge_batch("rvb-batch", bid, [x[0] for x in c], body=body)
                    else:
                        self.row("rvb-batch", bid, f"pending auto: would merge {', '.join(x[0].stem for x in c)} superseded-by:{bid}")

    def new_id(self, prefix, cwd, paths):
        return fit_id(f"{prefix}-", f"{id_name(pathlib.Path(cwd).name)}-{hashlib.sha1(','.join(sorted(p.stem for p in paths)).encode()).hexdigest()[:6]}")

    def fill(self):
        kind = _HOOKS["fill"]().KIND
        fby = {}
        for p in sorted(self.q.glob("*.md")):
            k = p.stem.partition("-")[0]
            if k not in K2G or "-" not in p.stem or _skip(p, self.now, self.sw, self.rm, self.touched):
                continue
            try:
                h, body = _cbrief.parse_headers(p.read_text(errors="replace"))
            except OSError:
                continue
            if h.get("cwd") and kind[k][:40] in body and not set(h) - CARRY:
                fby.setdefault((K2G[k], _group_key(h, body, p.stem, _prio(p, self.rm))), []).append(p)
        for (g, key), ps in sorted(fby.items()):
            if len(ps) <= 1:
                continue
            bid = self.new_id(g, key[0], ps)
            if self.dry or _auto(self.conf, "fill", ("fill-kind",)):
                self.merge_batch("fill", bid, ps)
            else:
                self.row("fill", bid, f"pending auto: would merge {', '.join(p.stem for p in ps)} superseded-by:{bid}")

    def rvland(self):
        rvgroups = {}
        for p in sorted(self.q.glob("rv-land-*.md")):
            if p.name in self.touched or self.now - _mtime(p) < 5 or _prio(p, self.rm) >= 9:
                continue
            try:
                h, body = _cbrief.parse_headers(p.read_text(errors="replace"))
            except OSError:
                continue
            if h.get("lane", "any") in ("", "any") or set(h) - CARRY or not RV_LAND_RE.match(body.lstrip()):
                continue
            rvgroups.setdefault(_group_key(h, body, p.stem, _prio(p, self.rm)), []).append(p)
        mmdd = time.strftime("%m%d", time.gmtime(self.now))
        for key, ps in sorted(rvgroups.items()):
            lane, k = key[1], 1
            for c in rv_chunks(ps):
                while self.has(fit_id("rvb-land-", f"{lane}-{k}-{mmdd}b")):
                    k += 1
                self.merge_batch("rvb-batch", fit_id("rvb-land-", f"{lane}-{k}-{mmdd}b"), c, self.sw.brief_limit(lane))
                k += 1

    def run_files(self):
        self.file_merge()
        self.rv_reviews()
        return f"file-groomed made={self.made} merged={self.removed}" if self.made else ""

    def park(self, status):
        for tid in _stuck_cleanup(self.root, self.dry, status):
            self.row("stuck-clear", tid, "landed, redone ok, dropped or closed")
        park_go = _auto(self.conf, "park", ("parking",))
        stuck_txt = (self.root / "STUCK.md").read_text(errors="replace") if (self.root / "STUCK.md").exists() else ""
        for p in sorted(self.q.glob("*.md")):
            if _skip(p, self.now, self.sw, self.rm, self.touched):
                continue
            age = self.now - (_mtime(p) or self.now)
            if age <= float(self.conf.get("park_hours", 72)) * 3600 or _prio(p, self.rm) >= int(self.conf.get("park_pri", 8)):
                continue
            depth = restack._cont_count(p.stem)
            stuck = bool(stuck_txt and re.search(r"(?<![\w-])" + re.escape(p.stem) + r"(?![\w-])", stuck_txt))
            if depth < int(self.conf.get("park_depth", 3)) and not stuck:
                continue
            why_lin = f"{'stuck' if stuck else 'cont'} old {age / 3600:.0f}h cont-depth={depth} superseded-by:parked"
            if self.dry or not park_go:
                self.row("park", p.stem, ("dry: " if self.dry else "pending auto: ") + why_lin)
                if self.dry:
                    self.parked += 1
                    self.removed += 1
                continue
            try:
                d = self.root / "queue-parked"
                d.mkdir(exist_ok=True)
                p.rename(d / p.name)
            except OSError:
                continue
            with open(d / "REASONS.tsv", "a") as fh:
                fh.write(f"{_stamp(self.now)}\t{p.stem}\t{why_lin}\n")
            self.parked += 1
            self.removed += 1
            self.row("park", p.stem, why_lin)

    def pri(self):
        ready = ready_names(self.root)
        if not ready:
            return
        for p in sorted(self.q.glob("rbb-*.md")):
            if _skip(p, self.now, self.sw, self.rm, self.touched):
                continue
            try:
                text = p.read_text(errors="replace")
                h, _ = _cbrief.parse_headers(text)
            except OSError:
                continue
            if pathlib.Path(h.get("cwd", "")).name not in ready or _prio(p, self.rm) >= 7:
                continue
            if self.dry:
                self.row("pri", p.stem, "pri 7 (READY)")
                continue
            if not _rewrite(p, history.with_priority(text, 7)):
                continue
            self.touched.add(p.name)
            self.row("pri", p.stem, "pri 7 (READY)")

    def run(self):
        self.dead()
        self.dedupe()
        self.small()
        self.file_merge()
        status = [r.cells for r in history.rows(history.status_file(self.root))]
        self.rbb()
        self.fill()
        self.rvland()
        self.rv_reviews()
        self.park(status)
        self.pri()
        if self.missing and self.flag:
            missing = ", ".join(sorted(set(self.missing))[:12])
            self.flag(f"groom: {len(set(self.missing))} rb branch(es) gone without landing proof or successor; left queued: {missing}")
        after = len(list(self.q.glob("*.md"))) if not self.dry else self.before - self.dropped - self.removed + self.made
        detail = f"briefs_in={self.before} briefs_out={after} dropped={self.dropped} dup={self.dup} batched={self.rb_m}->{self.rb_b} parked={self.parked}"
        line = ("dry: " if self.dry else "") + "groomed " + detail
        if not self.dry:
            if self.before != after + self.dropped + self.removed - self.made:
                self.row("reconcile", "drift", f"before={self.before} after={after} dropped={self.dropped} merged={self.removed} made={self.made}")
            history.append(history.status_file(self.root), _stamp(self.now), "groom", "-", "groomed", detail)
        try:
            out = self.root / "out"
            out.mkdir(exist_ok=True)
            (out / "groom-dry.tsv").write_text("action\tid\tdetail\n" + "".join("\t".join(r) + "\n" for r in self.rows))
        except OSError:
            pass
        return line


def file_only(root, dry=False, conf=None, now=None):
    """Cheap queue-only file and rv-review batching, safe to run every ops_loop tick before dispatch."""
    root = pathlib.Path(root)
    now = time.time() if now is None else now
    conf = groom_conf(conf)
    if (root / "NO_GROOM").exists() or (root / "DRAIN").exists():
        dry = True
    try:
        sw, rm = _swarm(root), _run(root)
    except (Exception, SystemExit):
        return ""
    return _Groom(root, dry, conf, now, None, sw, rm).run_files()


def groom(root, dry=False, conf=None, now=None, flag=None):
    """Groom the queue: dead drops, dedupe, file/rv batch, rb batch, fill-kind merge, park, rbb pri. Returns the receipt line."""
    root = pathlib.Path(root)
    now = time.time() if now is None else now
    conf = groom_conf(conf)
    if (root / "NO_GROOM").exists() or (root / "DRAIN").exists():
        dry = True
    try:
        sw, rm = _swarm(root), _run(root)
    except (Exception, SystemExit) as e:
        return f"skipped: groom unavailable ({type(e).__name__}: {e})"
    return _Groom(root, dry, conf, now, flag, sw, rm).run()
