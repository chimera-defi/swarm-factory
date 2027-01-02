"""Queue choice for the runner: normalize, park, take, and the block reasons show reports; runner hooks arrive in _run."""
import logging
import os, pathlib, re, subprocess, sys, threading, time
from swarm.core import brief as _brief, config as _config, derived as _derived
from swarm.core import history as _history
from swarm.core import pools, settings, tools
from swarm.core.paths import fit_id
_run = None   # the runner module, set by configure: this module may not import it
_git = lambda *a, **k: _run.git(*a, **k)
_PASS = threading.local()   # active take() pass: {key: answer}, set only inside claim_pass()

class claim_pass:
    """Share public and delivery eligibility scans within take(), including nested passes.
    Recheck lane readiness and ownership on every ask, including after recursive calls."""
    def __enter__(self):
        self._own = getattr(_PASS, "d", None) is None
        if self._own: _PASS.d = {}
        self._pools = pools.claim_pass(); self._pools.__enter__()
        return self
    def __exit__(self, *exc):
        self._pools.__exit__(*exc)
        if self._own: _PASS.d = None
        return False

def _memo(key, fn, *a):
    d = getattr(_PASS, "d", None)
    if d is None or key is None: return fn(*a)
    try:
        if key in d: return d[key]
    except TypeError: return fn(*a)   # an unhashable opts value: never cache
    v = fn(*a)
    try: d[key] = v
    except TypeError: pass
    return v

def _opts_key(opts):
    try: return tuple(sorted((opts or {}).items()))
    except (TypeError, AttributeError): return None

def configure(run_module=None):
    """Wire the runner module; called once by the runner at import."""
    global _run
    if run_module is not None: _run = run_module

def normalize_text(text):
    """Rewrite a ---frontmatter brief to the cwd:/lane: header form that every reader of a brief file expects; no file touched."""
    text = (text or "").lstrip("\ufeff\r\n")
    if text.split("\n", 1)[0].rstrip() != "---": return text
    if not (m := re.match(r"---[ \t]*\n(.*?)\n---[ \t]*\n(?:[ \t]*\n)*", text, re.S)):
        raise ValueError(f"{_brief.FRONTMATTER_NOT_CLOSED}: no closing ---")
    h, body = dict(re.findall(r"^(\w+):[ \t]*(.*?)[ \t]*$", m[1], re.M)), text[m.end():]
    for k in ("cwd", "lane", "by", "where", "model", "tier", "priority", "pri", "session", "keep", "parallel", "campaign", "privacy"):
        if k in h: h[k] = re.sub(r"[ \t]+#.*$", "", h[k]).strip("\"'`")
    cwd = h.get("cwd") or ((r := re.match(r"Repo:?[ \t]+(\S+)", body)) and r[1].rstrip(".,;:").strip("\"'`"))
    if not cwd: raise ValueError(f"{_brief.NO_CWD}: no cwd: key and no 'Repo <path>' first line")
    keys = "".join(f"{k}: {h[k]}\n" for k in ("by", "notify", "where", "host_why", "run", "collect", "paths", "model", "tier", "priority", "pri", "session", "keep", "parallel", "frame", "consumes", "scratch", "check", "output", "review", "worktree", "branch", "campaign", "campaign_from", "after", "repo", "commit", "privacy", "media", "cache") if h.get(k))
    return f"cwd: {os.path.expanduser(cwd)}\nlane: {settings.effective_lane(h.get('lane') or 'any')}\n{keys}{body}"

def normalize(f):
    """Rewrite a ---frontmatter brief to the cwd:/lane: header form that every reader of a brief file expects (mtime kept: FIFO)."""
    text = _run._read_brief_cached(f)[0]
    new = normalize_text(text)
    if new == text: return
    old = f.stat(); f.write_text(new); os.utime(f, (old.st_atime, old.st_mtime)); _run._invalidate_brief_cache(f)

def move(f, d):
    """Rename brief f into directory d with the prune race guarded: a vanished file must not kill the worker thread (B8)."""
    try: f.rename(d / f.name)
    except OSError as e: _run.note("-", f.stem, "move failed", str(e)[:80]); return
    if d == _run.DONE: _run.done_push.completion_push([f.stem], background=True)

def diff_limit(tool):
    """Longest diff a tool without a checkout is sent, in bytes: its own number, or the name of a runner limit."""
    return tool.diff_max if isinstance(tool.diff_max, int) else getattr(_run, tool.diff_max or "SUBQ_MAX")

def _want(want):
    """Want with an ignored pin (brief.ignored_lane_pins in the routing config) read as any."""
    return "any" if want in (settings.get("brief.ignored_lane_pins", pools.R) or []) else want


def lane_brief_mine(lane, want, tid, cwd, body, opts, rv, tier, age, pinned_only, long_wait=False, prefer_delivery=True):
    """(mine, the diff a tool without a checkout would get): whether lane's family may claim this brief, owned here for both the scan and the waiting answer."""
    want = _want(want)
    M = pools.R["lanes"].get(lane, {}); tool, diff = tools.of(M), None
    same_pool = want != "free" and want in pools.R["lanes"] and _run.pooled(lane) and pools.R["lanes"][want].get("pool") == M.get("pool")
    open_to_all = want == "any" and settings.lane(M, "any")
    free_pool = want == "free" and _run.routing.is_free_lane(M, lane)
    if not tool.checkout:
        if rv and ((tool.any_review and settings.lane(pools.R["lanes"].get(want) or {}, "keep_pins") != "always") or open_to_all or free_pool or want == lane and not tool.builds): diff = _run.subq_diff(cwd, body, diff_limit(tool))
        mine = (want == lane and tool.builds) or (free_pool and (tool.builds or tool.any_review)) or diff is not None or delivery_brief(lane, tid, want, cwd, body, opts, rv)
    else: mine = (rv or tool.builds) and (want == lane or same_pool or want in settings.lane(M, "also_takes") or open_to_all or free_pool or (rv and tool.any_review and settings.lane(pools.R["lanes"].get(want) or {}, "keep_pins") != "always"))
    if settings.lane(M, "reserve") and want != lane: mine = tier == 0 and not rv and (long_wait or age > 1800)
    if prefer_delivery and mine and want != lane and delivery_first(lane, tid, want, cwd, body, opts, rv, tier, age): mine = False
    if pinned_only: mine = mine and want == lane
    return mine, diff

def kept_pin(want, lane):
    """A brief pinned to a lane with keep_pins goes to no other lane."""
    want = _want(want)
    return want != "any" and want != lane and settings.lane(pools.R["lanes"].get(want) or {}, "keep_pins") == "wait"

def box_may_take(want, lane, sbxbrief):
    """A brief pinned to a lane with keep_pins: always goes elsewhere only as a sandbox command that the pinned lane itself cannot run: a boxes-only lane with no box support cannot run it anywhere, any other pinned lane can still run it on this host."""
    want = _want(want)
    if want == "any" or want == lane or settings.lane(pools.R["lanes"].get(want) or {}, "keep_pins") != "always": return True
    if not (sbxbrief and pools.LANES[lane][0] and _run.box_available()): return False
    W = pools.R["lanes"].get(want) or {}
    return bool(W.get("boxes_only") and _run.box_block_reason(want))

def left_to_pool(L, tid, want, cwd, body, opts, rv, tier, age):
    """A public brief that waited wait_s is left to the pool named in the lane's defer_to while a member there can really start it, for its first 30 minutes. A free lane never defers."""
    want = _want(want)
    if _run.routing.is_free_lane(L): return False
    pool = settings.lane(L, "defer_to")
    return bool(pool and want == "any" and settings.lane(L, "wait_s") < age < 1800 and _run.public_brief(cwd, body, opts, tid)
                and pools.pool_can_take(pool, tid, want, cwd, body, opts, rv, tier, age))


def park(f, why):
    """A brief that can't be parsed waits in queue-parked/ with its reason in STATUS; done/ would look finished."""
    try:
        parked = _run.ROOT / "queue-parked"; parked.mkdir(exist_ok=True)
        dest = parked / f.name
        f.rename(dest if not dest.exists() else parked / f"{f.stem}.{time.time_ns()}.md")
        _run.note("-", f.stem, "bad brief", _run.brief_reason.named(why))
    except OSError as e: print(f"park {f.name}: {e}", file=sys.stderr)

def parallel_repo(cwd):
    """True when the routing repos.parallel setting is true or lists this git repo (a dir or its toplevel)."""
    p = pools.R.get("repos", {}).get("parallel")
    if p is not True and not isinstance(p, list): return False
    top = _run.repo_path(cwd, "--show-toplevel")
    if not top: return False
    if p is True: return True
    dirs = {os.path.realpath(cwd), os.path.realpath(top)}
    for x in p:
        xp = os.path.expanduser(x)
        if not os.path.isabs(xp): xp = os.path.join(_run.W, xp)
        if os.path.realpath(xp) in dirs: return True
    return False

def parallel_task(task):
    """True when a build brief in this git repo runs in its own worktree by default; rv and parallel: no opt out."""
    if task["id"].startswith("rv") or task.get("opts", {}).get("parallel") == "no": return False
    return parallel_repo(task["cwd"])
def write_files(opts, body):
    """Files a brief names as its write set: paths: header if present, else write-intent lines and fenced Files: lists."""
    if (opts or {}).get("paths"): return {x for x in re.split(r"[,\s]+", opts["paths"].strip()) if x}
    return _brief.body_write_files(body)

def _repo_top(cwd):
    return os.path.realpath(_run.repo_path(cwd, "--show-toplevel") or cwd)

def overlapping_taken(cwd, files, own_name, detail=False, taken=None):
    """Blocking taken id when a brief already in taken/ for the same repo names any of the same write-set files (detail=(id, file), else the id or "")."""
    if not files: return (None, None) if detail else ""
    repo = _repo_top(cwd)
    for p in pathlib.Path(_run.TAKEN if taken is None else taken).glob("*.md"):
        if p.name == own_name: continue
        try: _text, headers, b = _run._read_brief_entry(p)
        except OSError: continue
        if not headers.get("cwd") or _repo_top(headers["cwd"]) != repo: continue
        ov = files & write_files(_brief.options(headers), b)
        if ov: return (p.stem, sorted(ov)[0]) if detail else p.stem
    return (None, None) if detail else ""

_REPORT_PATH = re.compile(r"^(?:reports|out)/|^[^/]+\.(?:md|tsv|png|jpe?g|webp|gif|bmp|avif)$", re.I)

def read_only_job(tid, opts, body=""):
    """True when the brief is a read-only survey or report (scan/plan kind, or report-only/writes-nothing text) that names no code file to write: it writes nothing to the checkout, so the per-repo writer cap does not hold it."""
    if any(not _REPORT_PATH.match(f) for f in write_files(opts, body)): return False
    text = "".join(f"{k}: {v}\n" for k, v in (opts or {}).items()) + (body or "")
    return (_run.telemetry.brief_type(tid, text) in ("scan", "plan")
            or bool(_config.REPORT_ONLY_TEXT.search(text) or _config.WRITES_NOTHING.search(text)))

def repo_slot(cwd, rv, opts, stem, body=""):
    """(par, key): whether a build brief runs in its own worktree of a repos.parallel repo, and its running-set key."""
    par = not rv and opts.get("parallel") != "no" and parallel_repo(cwd)
    key = cwd + "#rv" if rv else cwd
    if opts.get("where") in ("sandbox", "sandbox-or-local") and opts.get("run"): key = f"sandbox#{stem}"
    elif read_only_job(stem, opts, body): key = f"readonly#{cwd}\0{stem}"
    elif par: key = f"parallel#{cwd}\0{stem}"
    return par, key

def _cap_reason(cwd, rv, par, key, opts, keys):
    if rv or par: return ""
    if cwd in _run.SHARED or (opts.get("where") in ("sandbox", "sandbox-or-local") and opts.get("run")): return ""
    n = keys.count(key)
    return f"repo cap {n}/1" if n >= 1 else ""

def _overlap_reason(cwd, rv, opts, body, own, taken=None):
    if rv: return ""
    hit = overlapping_taken(cwd, write_files(opts, body), own, detail=True, taken=taken)
    return f"overlap {hit[1]} with {hit[0]}" if hit[0] else ""

def repo_block_reason(cwd, rv, par, key, opts, body, fname):
    """Why this repo's rules stop the brief now ("" when free): one writer in this checkout, or a write-set overlap. A review only reads. A worktree job is not capped."""
    if not rv:
        if _cap_reason(cwd, rv, par, key, opts, _run.running): return "repo cap"
        if _overlap_reason(cwd, rv, opts, body, fname): return "write-set overlap"
    return ""

def _cooling_reason(tid, base_too=False):
    now = time.time()
    if now < _run.cooling.get(tid, 0):
        full = getattr(_run, "BOX_FULL", None)
        if full and tid in full and _run.box_slot_free():
            full.pop(tid, None); _run.cooling.pop(tid, None)
            return ""
        return "cooling"
    return "cooling" if base_too and now < _run.cooling.get(_run.base(tid), 0) else ""

def _model_family_ok(lane, model):
    """True when the lane's models sit in the brief pin's model family: the exact id, or the family name inside one of its ids."""
    if not model: return True
    L = pools.R["lanes"].get(lane) or {}
    try: pms = [str(x) for x in pools.pool_models(L) if x]
    except Exception: pms = [str(L.get("model") or "")]
    m = str(model).strip()
    if m in pms: return True
    low = m.lower()
    return low == str(lane).lower() or any(low in x.lower() for x in pms)

def lane_serves_kind(L, kind, tid=None, text=""):
    """True when the lane's `only` accepts this brief: rv/build by id prefix (wrong_type), a comma list by the brief type wrong_type reads from the tid and text; without tid/text the kind alone decides, as before."""
    only = settings.lane(L, "only")
    if not only: return True
    if only in ("rv", "build"): return not wrong_type(L, tid or kind)
    from swarm.core import telemetry
    k = str(tid or kind)
    if not text and k in ("build", "review", "scan", "plan"): bt = k
    else: bt = telemetry.brief_type(k if "-" in k else f"{k}-", text)
    return bt in settings.only_types(only)

def model_served(lanes, kind, model, tid=None, text=""):
    """True when some lane whose models sit in the pin's family serves this brief, so a `model:` line pins nothing no lane can claim."""
    if not model: return True
    m = str(model).strip()
    for n, L in (lanes or {}).items():
        if not isinstance(L, dict): continue
        try: pms = [str(x) for x in pools.pool_models({**L, "model": L.get("model") or ""}) if x]
        except Exception:
            pms = [str(x) for x in [L.get("model"), *((L.get("models") or []) if isinstance(L.get("models"), list) else []),
                                    *(v for k, v in L.items() if k.endswith("_model"))] if x]
            b = L.get("boost")
            if isinstance(b, dict) and b.get("model"): pms.append(str(b["model"]))
        if m not in pms and m.lower() != str(n).lower() and not any(m.lower() in x.lower() for x in pms): continue
        if not lane_serves_kind(L, kind, tid, text): continue
        return True
    return False


def _pin_family_may_take(model, tid, cwd, body, opts):
    """True when some lane of the brief pin's model family may take this brief's repo under the public-only rule claim uses (lane_refuses_brief's privacy gate); busy or capped lanes still may, so only a family whose every lane is refused forever counts."""
    for k in pools.LANES:
        if not _model_family_ok(k, model): continue
        if pools.LANES[k][2] and public_start_reason(tid, cwd, body, opts): continue
        return True
    return False


def wrong_type(L, tid, body="", opts=None, pinned=False):
    """The lane's `only` rules this brief out: rv, build, or a comma list of brief types, which a job pinned to the lane passes."""
    only = settings.lane(L, "only")
    if not only: return False
    if only in ("rv", "build"): return tid.startswith("rv") != (only == "rv")
    if pinned or not body: return False
    return _run.telemetry.brief_type(tid, "".join(f"{k}: {v}\n" for k, v in (opts or {}).items()) + body) not in settings.only_types(only)

def _own_skip(f, lane, want, own, mine, pinned_only, sbxbrief, opts=None, body=""):
    want = _want(want)
    if kept_pin(want, lane): return "pinned", ""
    if want == "free" and not _run.routing.is_free_lane(pools.R["lanes"].get(lane, {}), lane): return "pinned", ""
    if lane in _run.tried.get(_run.base(f.stem), ()) or lane in _run.fast_tried.get(_run.base(f.stem), ()): return "tried", "tried"
    if (opts or {}).get("model") and not _model_family_ok(lane, opts.get("model")): return "model family", "model_family"
    if (own and not mine) or (not own and (not pools.LANES[lane][0] or (pinned_only and want != lane))):
        return ("pinned" if pinned_only else "kind"), ""
    if not own and not box_may_take(want, lane, sbxbrief): return "pinned", ""
    if wrong_type(pools.R["lanes"].get(lane, {}), f.stem, body, opts, want == lane): return "kind", ""
    return "", ""

def _after_skip(f, opts):
    if not opts.get("after"): return ""
    why = after_block(f.stem, opts["after"])
    if why in ("", "wait"): after_dead.pop(f.stem, None)
    if why == "wait" or (why and time.time() - after_dead.setdefault(f.stem, time.time()) < _run.AFTER_GRACE_S): return "after"
    after_dead.pop(f.stem, None); assert not why, why
    return ""
_ENDED = [None, {}, {}]
after_dead = {}

def ended():
    """(last results, groom moves) by base id, re-read only when the status ledger or groom's INDEX.tsv/DUPS.tsv changed."""
    files, stamp = [_history.status_file(_run.ROOT), _run.ROOT / "queue-merged/INDEX.tsv", _run.ROOT / "queue-merged/DUPS.tsv"], []
    for p in files:
        try: st = p.stat(); stamp.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError: stamp.append((str(p), 0, 0))
    if _ENDED[0] != stamp:
        rows, last, moved = [], {}, {}
        for p in files:
            try: rows.append([l.split("\t") for l in p.read_text(errors="replace").splitlines()])
            except OSError: rows.append([])
        def moved_to(member, to, when):
            if _run.base(member) != _run.base(to) and when >= moved.get(_run.base(member), (0,))[0]: moved[_run.base(member)] = (when, _run.base(to))
        for c in rows[0]:
            if len(c) < 4: continue
            kind, to = _history.parse_why(" ".join(c[4:5])) if c[3] == "dropped" else ("", "")
            if kind in ("dup-of", "superseded-by", "carried-by"): moved_to(c[2], to, _run.sr.row_stamp(c)[0] or 0)
            elif _run.sr.report_outcome(c) in ("ok", "fail") or c[3] in ("dropped", "stuck", "bad brief") or (c[3] == "skipped" and not " ".join(c[4:]).startswith("superseded")): last[_run.base(c[2])] = c
        for c in rows[1] + rows[2]:
            if len(c) > 2 and (when := _run.sr.ts_epoch(c[2])): moved_to(c[1], c[0], when)
        _ENDED[:] = [stamp, last, moved]
    return _ENDED[1:]

def after_block(tid, ids):
    """`after: ID[,ID]`: "" once every named job (its -cont/-retry chain, split parts, or the batch or duplicate groom moved it to) ended ok or landed, "wait" while one is queued or running, else why it never will."""
    live_ids = {_run.base(p.stem) for d in (_run.TAKEN, _run.QUEUE) for p in d.glob("*.md")}
    last, moved = ended()
    todo, wait = list(dict.fromkeys(_run.base(x) for x in re.split(r"[,\s]+", ids) if x)), False
    for b in todo:
        path = [b]
        while not {b, f"split-{b}"} & live_ids and (m := moved.get(b)) and m[0] >= (_run.sr.row_stamp(last[b])[0] or 0 if b in last else 0):
            b = m[1]
            if b in path: return f"after: {b} was dropped as a duplicate of itself ({' -> '.join(path)})"
            path.append(b)
        c = last.get(b)
        if b == _run.base(tid): return "after: names the brief itself"
        if {b, f"split-{b}"} & live_ids: wait = True
        elif fit_id("", b, "-s1") in live_ids or fit_id("", b, "-s1") in last: todo += [fit_id("", b, "-s1"), fit_id("", b, "-s2")]
        elif not c: return f"after: {b} is not queued and has no result"
        elif _run.sr.report_outcome(c) != "ok" and c[3] != "skipped" and not " ".join(c[4:5]).startswith("landed"): return f"after: {b} ended {c[3]}"
    return "wait" if wait else ""

def taken_slots(root=None):
    """Running-slot keys of the briefs in taken/ (for show outside the daemon)."""
    keys = []
    for p in (pathlib.Path(root) / "taken" if root else _run.TAKEN).glob("*.md"):
        try:
            _text, headers, body = _run._read_brief_entry(p)
            if not headers.get("cwd"): continue
            keys.append(repo_slot(headers["cwd"], p.stem.startswith("rv"), _brief.options(headers), p.stem, body)[1])
        except (OSError, ValueError): continue
    return keys

DRAIN_LIMIT = 600   # seconds one restart try waits before it is deferred
def drain_limit():
    """Seconds a drain restart waits: schedule.drain_limit_s of the routing config, default 600."""
    try:
        v = (_config.load().get("schedule") or {}).get("drain_limit_s")
        return max(0, int(DRAIN_LIMIT if v is None else v))
    except (OSError, ValueError, TypeError, SystemExit): return DRAIN_LIMIT

def draining(root=None):
    """"" for no DRAIN; "restart" for a restart drain (a plain restart writes it while it waits for running jobs, so new host starts wait); "manual" stops every start."""
    r = pathlib.Path(root) if root else _run.ROOT
    try: txt = (r / "DRAIN").read_text(errors="replace").strip()
    except FileNotFoundError: return ""
    except OSError: return "manual"
    if txt != "restart": return "manual"
    if _pend_dead(r): return ""   # the waiting restart died: its flag no longer guards the drain
    return "restart"

def awaited_children(root=None):
    """Ids a running job is blocked on in `swarm wait`: a restart drain lets those start, or the restart would wait for a job that waits for the restart."""
    r = pathlib.Path(root) if root else _run.ROOT
    ids = set()
    for f in (r / "live").glob("wait.*"):
        try:
            pid = int(f.name.split(".", 1)[1])
            if not os.path.exists(f"/proc/{pid}"): f.unlink(missing_ok=True); continue
            ids.update(f.read_text().split())
        except (OSError, ValueError): continue
    return ids

def drain_tail():
    """True when every job from before the drain is done or adoptable: box starts pause too, since one is always still
    setting up and the restart would wait for ever."""
    try: since = (_run.ROOT / "DRAIN").stat().st_mtime
    except OSError: return False   # lifted a moment ago
    def old(tid):
        try: return float((_run.ROOT / "live" / f"{tid}.start").read_text()) < since
        except (OSError, ValueError): return True
    return not any(old(f.stem) and not _run.box_record(f.stem) for f in _run.TAKEN.glob("*.md"))

def _pend_dead(root):
    """True when .restart_pending sits there but its waiting process is gone or its expiry passed."""
    try: text = (root / ".restart_pending").read_text()
    except OSError: return False
    nums = re.findall(r"\d+(?:\.\d+)?", text)
    pid = int(float(nums[0])) if nums else None
    exp = float(nums[1]) if len(nums) > 1 else None
    if not pid: return False   # a flag without a pid cannot prove its restart dead
    try: gone = not os.path.exists(f"/proc/{pid}")
    except OSError: gone = True
    return gone or (exp is not None and time.time() >= exp)

def _host_held(root=None):
    """Host-load hold latch with no STATUS side effect (for `swarm show`)."""
    try: load = float(open("/proc/loadavg").read().split()[0])
    except OSError: return False
    high, low = _run.load_limits()
    if load > high or not _run.mem_ok(): return True
    if load > low:
        held = [r.status.startswith("start hold") for r in _history.rows(_history.status_file(pathlib.Path(root) if root else _run.ROOT))
                if r.lane == "host" and r.status.startswith(("start hold", "load ok"))]
        return bool(held) and held[-1]
    return False

def _hold_reason(root=None):
    """(why, waits) for the host-load hold a queued brief prints: why it holds and what it waits for."""
    try: load = float(os.getloadavg()[0])
    except OSError: load = None
    high = low = None
    lim = getattr(_run, "load_limits", None)
    if callable(lim):
        try: high, low = lim()
        except Exception: high = low = None
    mem = getattr(_run, "mem_ok", None)
    if callable(mem) and not mem():
        return "low memory", "free memory"
    if load is not None and high is not None and load > high:
        return f"host load {load:.0f} over stop {high:g}", f"host load under {low:g}" if low is not None else "host load under the resume threshold"
    if load is not None and low is not None and load > low:
        try:
            rows = _history.rows(_history.status_file(pathlib.Path(root) if root else _run.ROOT))
            held = [r.status.startswith("start hold") for r in rows if r.lane == "host" and r.status.startswith(("start hold", "load ok"))]
            if held and held[-1]:
                return f"host load {load:.0f} over resume {low:g}", f"host load under {low:g}"
        except Exception as exc: logging.getLogger(__name__).debug("host hold history read failed: %s", type(exc).__name__)
    return "host load hold", "host load under the resume threshold"


def _box_wait(root, tid):
    """What a box-eligible brief waits for beside the load: busy boxes and its queue position."""
    root = pathlib.Path(root) if root else _run.ROOT
    try:
        live = lambda n: (root / "live" / n).read_text().strip() if (root / "live" / n).is_file() else ""
        busy, ssh = live("a37_busy"), sum(1 for l in live("ssh_dids").splitlines() if l.strip())
        if ssh:
            m = re.fullmatch(r"(\d+)(/.*)?", busy)
            busy = f"{int(m[1]) + ssh}{m[2] or '/?'}" if m else str(ssh)
    except Exception: busy, ssh = "", 0
    files = sorted((root / "queue").glob("*.md"), key=lambda f: f.stat().st_mtime) if (root / "queue").is_dir() else []
    try:
        files.sort(key=lambda f: (tier_of(f), -priority_of(f), f.stat().st_mtime))
    except Exception as exc: logging.getLogger(__name__).debug("queue sort key failed: %s", type(exc).__name__)
    names = [f.stem for f in files]
    if tid not in names: pos = ""
    else: pos = f"queue position {names.index(tid) + 1} of {len(names)}"
    boxes = f"boxes {busy} busy" if busy else ""
    return ", ".join(p for p in (boxes, pos) if p)


def blocked_detail(cwd, opts, body, tid, keys=None, root=None):
    """Show's blocking rule for a queued brief: repo cap N/N, overlap FILE with ID, cooling, hold, or ""."""
    root = pathlib.Path(root) if root else _run.ROOT
    rv = tid.startswith("rv")
    par, key = repo_slot(cwd, rv, opts, tid, body)
    keys = list(_run.running) if keys is None else keys
    if cap := _cap_reason(cwd, rv, par, key, opts, keys): return cap
    if ov := _overlap_reason(cwd, rv, opts, body, tid + ".md", root / "taken"): return ov
    if why := _cooling_reason(tid, base_too=True): return why
    if draining(root): return "hold"
    if _host_held(root):
        kind = "host only" if _run.host_only(tid, opts, cwd, body) else "box eligible"
        why, waits = _hold_reason(root)
        if kind == "box eligible": waits = f"{waits} or a free box slot"
        line = f"hold ({kind}): {why}; waiting for {waits}"
        if kind == "box eligible":
            more = _box_wait(root, tid)
            if more: line += f"; {more}"
        return line
    return ""

def queue_reasons(root, held=""):
    """Why each queued brief waits, in one pass over queue: the global hold, repo cap/overlap, cooling, after or host hold."""
    root = pathlib.Path(root)
    try:
        keys = list(_run.running) if _run is not None and _run.running else taken_slots(root)
    except Exception:
        try: keys = taken_slots(root)
        except Exception: keys = []
    out = {}
    for p in sorted((root / "queue").glob("*.md")) if (root / "queue").exists() else []:
        tid = p.stem
        try:
            _text, headers, body = _brief._read_brief_entry(p)
            cwd = headers.get("cwd")
            if not cwd: continue
            opts = _brief.options(headers)
            why = held
            if not why:
                try: why = blocked_detail(cwd, opts, body, tid, keys, root)
                except Exception: why = ""
            if not why and opts.get("after"):
                try:
                    a = after_block(tid, opts["after"])
                    if a == "wait": why = "after: " + opts["after"]
                    elif a: why = a
                except Exception as exc: logging.getLogger(__name__).debug("after block failed: %s", type(exc).__name__)
            out[tid] = why
        except (OSError, ValueError): continue
    return out


def queued_block(path, root=None):
    """Blocking rule for a queued brief file (`swarm show`), parsing it like take()."""
    try:
        _text, headers, body = _run._read_brief_entry(pathlib.Path(path))
        if not headers.get("cwd"): return ""
        root = pathlib.Path(root) if root else _run.ROOT
        keys = list(_run.running) or taken_slots(root)
        return blocked_detail(headers["cwd"], _brief.options(headers), body, pathlib.Path(path).stem, keys, root)
    except (OSError, ValueError): return ""

def _queue_files():
    files = []
    for f in _run.QUEUE.glob("*.md"):
        try:
            if time.time() - f.stat().st_mtime >= 5: normalize(f)
            files.append(f)
        except FileNotFoundError: pass
        except (OSError, ValueError) as e: park(f, str(e)[:200])
    return files

def _brief_findings(f, text, cached=True):
    """Header/task findings for a queued brief: cached per brief file when the read matched the file."""
    return _run._findings_cached(f) if cached else _run.brief_reason.findings(text)


def _reserved_briefs(files, lane=None):
    """Inside the start lock, protect the last fleet slots only while demand exists."""
    left = _run.TOTAL - sum(pools.active.values())
    if left > int(settings.get("schedule.host_reserve", pools.R)): return None
    protected = set()
    for f in files:
        try:
            if time.time() - f.stat().st_mtime < 5: continue
            _, headers, body = _run._read_brief_entry(f)
        except (OSError, ValueError): continue
        cwd = headers.get("cwd")
        if not cwd: continue
        opts = _brief.options(headers)
        if f.stem in _run.unpinned: opts.pop("where", None)
        if _run.host_only(f.stem, opts, cwd, body, lane) or (
                repo_path(cwd, "--show-toplevel") and not _run.sandbox_ssh.allowed(cwd)):
            protected.add(f)
    return protected if left > 0 and len(protected) >= left else None


def take(lane, sbx_only=False, box=False, floor=False):
    """Oldest brief this lane may run, as _take_scan, inside one claim pass (see claim_pass)."""
    with claim_pass():
        return _take_scan(lane, sbx_only, box, floor)

def _prepare_brief(f, lane, own, sbx_only, delivers, tiers):
    """Read, repair and screen one queued brief before the lane may take it; None when it is parked or skipped."""
    age = time.time() - f.stat().st_mtime
    try: text, headers, body = _run._read_brief_entry(f)
    except OSError as e: park(f, f"read failed: {e}"); return None
    fixed = _run.brief_reason.repair_cwd(text, f.stem)
    scan_cached = True
    if fixed != text:
        try:
            st = f.stat(); f.write_text(fixed); os.utime(f, (st.st_atime, st.st_mtime)); _run._invalidate_brief_cache(f)
        except OSError: scan_cached = False
        text = fixed; headers, body = _run._parse_brief(text)
    priv_hit = False
    hits = _run._privacy_scan_cached(f) if scan_cached else _run.routing.privacy_scan(text)
    unsafe = [(ln, n) for ln, n in hits if n in _run.routing.PRIVACY_UNSAFE]
    if unsafe:
        if own:
            for ln, n in unsafe: print(f"privacy {f.stem}:{ln} {n} (value withheld)")
        ln0, n0 = unsafe[0]
        park(f, f"private literal key/token line {ln0} ({n0}): rewrite the brief without the literal; name the secret by path or env var"); return None
    if hits and own:
        told = (f.stat().st_mtime_ns, tuple(sorted({n for _, n in hits})))
        if _run.privacy_told.get(f.stem) != told:
            _run.privacy_told[f.stem] = told
            for ln, n in dict.fromkeys(hits): print(f"privacy {f.stem}:{ln} {n} (value withheld)")
        priv_hit = True; fixed = _run.routing.mark_private(text)
        if fixed != text:
            old = f.stat()
            with pools.lock: f.write_text(fixed)
            os.utime(f, (old.st_atime, old.st_mtime)); _run._invalidate_brief_cache(f)
            text = fixed; headers, body = _run._parse_brief(text)
    found = _brief_findings(f, text, scan_cached)
    noncwd = [why for _ln, _line, why in found if not why.startswith(_run.brief_reason.CWD_NOT_DIR)]
    if noncwd: park(f, noncwd[0]); return None
    if sbx_only and not delivers and not re.search(r"(?m)^run:", text): return None
    cwd, want = headers.get("cwd", ""), headers.get("lane", "any")
    opts = _brief.options(headers)
    if priv_hit: opts["privacy"] = "private"
    if (why := _run.brief_reason.unreadable_host_error(text)): park(f, why); return None
    if _want(want) == "any" and want != "any":
        at = f.stat().st_mtime; _run.to_any(f); os.utime(f, (at, at)); _run.note(want, f.stem, "relaned", f"pinned to ignored lane {want}: any"); want = "any"
    if (mp := opts.get("model")) and not _pin_family_may_take(mp, f.stem, cwd, body, opts):
        old = f.stat()
        fixed = re.sub(r"(?m)^model: .*$\n?", "", text, count=1)
        if fixed != text:
            with pools.lock: f.write_text(fixed)
            os.utime(f, (old.st_atime, old.st_mtime)); _run._invalidate_brief_cache(f)
            _run.note(want, f.stem, "relaned", f"model pin {mp} has no lane that may take this repo: any")
            text = fixed; headers, body = _run._parse_brief(text); opts = _brief.options(headers)
            if priv_hit: opts["privacy"] = "private"
    if want in pools.LANES and settings.lane(pools.R["lanes"].get(want, {}), "keep_pins") != "always" and age >= 600 and not pools.R["lanes"].get(want, {}).get("pinned_only") \
            and (not pools.cap.get(want, 0) or pools.active.get(want, 0) < pools.cap[want]) \
            and not _delivery_ready(want, f.stem, want, cwd, body, opts, f.name.startswith("rv"), tiers[f], age):
        at = f.stat().st_mtime; _run.to_any(f); os.utime(f, (at, at)); _run.note(want, f.stem, "relaned", "pinned over 10 min with free cap: any"); want = "any"
    if (sess := opts.get("session")) and (why := _run.brief_reason.session_reason(sess)): park(f, why); return None
    if opts.get("where") == "host" and os.path.isdir(cwd) and not _run.host_need(f.stem, cwd, body, opts, lane):
        del opts["where"]; _run.unpinned.add(f.stem)
    return dict(age=age, cwd=cwd, want=want, opts=opts, body=body, found=found)

def _set_refuse_why(lane, scan_why):
    if scan_why:
        counts = {}
        for r in scan_why.values(): counts[r] = counts.get(r, 0) + 1
        _run.refuse_why[lane] = max(counts, key=lambda r: (counts[r], -_run.REFUSE_ORDER.index(r) if r in _run.REFUSE_ORDER else -99))
    else: _run.refuse_why.pop(lane, None)


def _take_scan(lane, sbx_only=False, box=False, floor=False):
    """Oldest brief this lane may run. An OpenCode lane also takes whatever is waiting on another lane. floor: under a load hold, only a brief that no box can run."""
    drain = draining()
    awaited = awaited_children() if drain == "restart" and not box else None   # None: any brief
    if drain == "manual" or awaited is not None and not awaited or drain and box and drain_tail() or time.time() < pools.lane_stops.get(lane, 0): return None
    yielding = pools.pool_yield(lane)
    with pools.lock: _run.skip_yields[lane] = yielding
    if yielding is True: return None
    yield_targets = pools.pool_yield_targets(lane, time.time()) if yielding == "share" else set()
    L = pools.R["lanes"].get(lane, {})
    if pools.used_up(L, lane): return None
    payg_overflow = yielding == "share" and str(L.get("billing", "")).lower() == "payg"
    over_target = yielding == "share" and pools.over_quota_target(lane)
    pinned_only, pooled_lane = bool(L.get("pinned_only")), _run.pooled(lane)
    starved_targets = set()
    if yielding == "share":
        ready, counts, fair, starving = pools.pool_fair(lane, time.time())
        if lane not in ready or counts.get(lane, 0) >= fair.get(lane, 0): starved_targets = {k for k in starving - {lane} if not pools.over_quota_target(k)}
    peer_share = {}
    def peer_yields(q):
        if q not in peer_share: peer_share[q] = bool(pools.pool_yield(q))
        return peer_share[q]
    with pools.lock:
        files = _queue_files()
        protected = _reserved_briefs(files, lane)
        if protected is not None: files = [f for f in files if f in protected]
        tiers = {f: _run.tier_of(f) for f in files}   # one pass: w0 only changes GENERIC (sweep) ids, re-tiered below
        if any(t == 0 for t in tiers.values()):
            for f, t in tiers.items():
                if t == 1 and not f.stem.startswith("rv") and GENERIC.match(f.stem): tiers[f] = _run.tier_of(f, True)
        prios = {f: _run.aged_priority(f) for f in files}
        reserve = settings.lane(L, "reserve"); long_wait = reserve and _run.stuck_s() > 30; tool = tools.of(L)
        files.sort(key=lambda f: queue_order_key(f, tiers[f], prios[f]))
        counted, scan_why = set(), {}
        def refused(f, reason, sk=None):
            scan_why[f.name] = reason
            if sk and (f.name, sk) not in counted: counted.add((f.name, sk)); _run.skip_counts[sk] += 1
        # A sandbox pass can only take a sandbox command or a delivery build: a lane that delivers nothing reads no more of the other briefs.
        delivers = bool(tool.delivers and L.get("sandbox"))
        for own in (True, False):
            for f in files:
                if not f.exists() or time.time() - f.stat().st_mtime < 5: continue
                if awaited is not None and f.stem not in awaited and _run.base(f.stem) not in awaited: continue
                prep = _prepare_brief(f, lane, own, sbx_only, delivers, tiers)
                if prep is None: continue
                age, cwd, want, opts, body, found = prep["age"], prep["cwd"], prep["want"], prep["opts"], prep["body"], prep["found"]
                try:
                    cwd, body = rv_retarget(f.name, cwd, body, opts)
                    if found and not os.path.isdir(cwd): park(f, found[0][2]); continue
                    assert os.path.isdir(cwd), f"{_run.brief_reason.CWD_NOT_DIR}: {cwd}"
                    if (box or L.get("boxes_only") and not sbx_only) and not _run.box_candidate(
                            lane, dict(id=f.stem, cwd=cwd, opts=opts, brief=body)):
                        refused(f, "no box"); continue
                    if floor and not _run.host_only(f.stem, opts, cwd, body, lane):
                        if want == lane and age >= 600 and not f.stem.startswith(("rv", "rv2")) \
                                and _run.box_block_reason(lane) and _run.box_slot_free():
                            at = f.stat().st_mtime; _run.to_any(f); os.utime(f, (at, at)); _run._invalidate_brief_cache(f)
                            _run.note(want, f.stem, "relaned", "host hold: pinned to a lane no box can take; any")
                            continue
                        refused(f, "host load"); continue
                    if sbx_only and not (opts.get("where") in ("sandbox", "sandbox-or-local") and opts.get("run")):
                        # Delivery builds also run remotely, without a host start gap.
                        if not _delivery_ready(lane, f.stem, want, cwd, body, opts, f.name.startswith("rv"), tiers[f], age): continue
                    if why := _after_skip(f, opts): refused(f, why); continue
                except (OSError, ValueError, AssertionError) as e:
                    park(f, _run.brief_reason.named("fewer than 3 lines" if "unpack" in str(e) else str(e)[:200])); continue
                rvf = f.name.startswith("rv"); tierf = tiers.get(f, 1)
                if rvf and all(_run.rv_no_diff(cwd, body, look(f.stem, cwd) or "HEAD") for look in (_run.reviewed_branch_recent, _run.reviewed_branch)):
                    move(f, _run.DONE); _run.note("-", f.stem, "skipped", "no diff against its base"); continue
                payg_self = _run.routing.lane_kind(pools.R["lanes"].get(lane, {}), lane) == "payg"
                same_pool = want in pools.R["lanes"] and pooled_lane and pools.R["lanes"][want].get("pool") == L.get("pool")
                targets = yield_targets if age < 120 or payg_overflow or payg_self or over_target else starved_targets
                if want == lane and age >= 600: targets = set()
                if targets and not box:   # a box job takes no host slot: never yield it to a peer that is load-held or otherwise cannot start it now
                    able = {q for q in targets if not _run.lane_refuses_brief(q, f.stem, want, cwd, body, opts, rvf, tierf, age, check_host=age >= 120 and not payg_self)
                             and _run.skip_yields.get(q) not in (True, "share") and not peer_yields(q)}
                    pool_pin = pooled_lane and not pinned_only and (want == lane or same_pool)
                    if able and (want == "any" or want in able or pool_pin):
                        if (f.name, "starved_peers") not in counted:
                            counted.add((f.name, "starved_peers")); _run.skip_counts["starved_peers"] += 1; _run.skip_by.setdefault(lane, set()).update(able)
                        refused(f, "yield"); continue
                if pools.over_go(lane, f.stem, want, cwd, body, opts, rvf, tierf, age): refused(f, "quota"); continue
                if left_to_pool(L, f.stem, want, cwd, body, opts, rvf, tierf, age): refused(f, "defer"); continue
                if not tool.builds and rvf and _run.skip_reason(f.stem, cwd, body, fresh=False, commit=opts.get("commit", "")) and (why := _run.skip_reason(f.stem, cwd, body, commit=opts.get("commit", ""))):   # a scan answer alone never ends a job
                    if why.startswith("review still running"): refused(f, why); continue
                    move(f, _run.DONE); _run.note("-", f.stem, "skipped", why); continue
                if why := _box_first(lane, f.stem, want, cwd, body, opts, rvf, tierf, age): refused(f, why); continue
                if _api_review_retry(L, f.stem, want): refused(f, "needs a lane with a checkout"); continue
                mine, diff = lane_brief_mine(lane, want, f.stem, cwd, body, opts, rvf, tiers.get(f), age, pinned_only, long_wait)
                if want == "any" and delivery_first(lane, f.stem, want, cwd, body, opts, rvf, tierf, age): refused(f, "pinned"); continue
                if reserve and want != lane and not mine: refused(f, "pinned"); continue
                if not tool.builds and diff is None and rvf and want == lane and (over := _run.subq_diff_over(cwd, body, diff_limit(tool))):
                    _run.note(lane, f.stem, "requeued", f"diff {over} B over the limit of {diff_limit(tool)}; {lane} -> any"); _run.to_any(f); continue
                sbxbrief = opts.get("where") in ("sandbox", "sandbox-or-local") and bool(opts.get("run"))
                why, sk = _own_skip(f, lane, want, own, mine, pinned_only, sbxbrief, opts, body)
                if why: refused(f, why, sk); continue
                if rvf and _run.same_model(f.stem, lane, age): refused(f, "same model"); continue
                rv = rvf
                par, key = repo_slot(cwd, rv, opts, f.stem, body)
                if why := repo_block_reason(cwd, rv, par, key, opts, body, f.name):
                    sk = "repo_cap" if why == "repo cap" else "overlap"; refused(f, sk, sk); continue
                if pools.LANES[lane][2] and (pw := public_start_reason(f.stem, cwd, body, opts)):
                    refused(f, "privacy", "priv_marker" if pw.startswith("private") else "non_public"); continue
                if why := _cooling_reason(f.stem): refused(f, why, why); continue
                if _run.host_wait(f.stem, opts, cwd, body, lane): refused(f, "host_only"); continue
                if (why := _run.skip_reason(f.stem, cwd, body, commit=opts.get("commit", ""))):
                    if why.startswith("review still running"): refused(f, why); continue   # hold the retry until the running review ends
                    move(f, _run.DONE); _run.note("-", f.stem, "skipped", why); continue
                if not tool.checkout and not rvf and not re.search(r"-cont\b", f.stem) and not delivery_brief(lane, f.stem, want, cwd, body, opts, rvf) \
                        and _run.small_edit_brief(tool, cwd, body, opts): opts["edit"] = True
                if tool.needs_repo and not _git(cwd, "rev-parse", "--show-toplevel"):
                    want == lane and park(f, f"no-repo: cwd is not in a git work tree: {cwd}"); continue
                try: f.rename(_run.TAKEN / f.name)
                except OSError as e: _run.note("-", f.stem, "take failed", str(e)[:80]); continue
                _run.running.append(key); pools.pool_count(lane)
                if rvf: _run.reviews._review_lane[f.stem] = lane
                _run.skip_yields[lane] = False; _run.refuse_why.pop(lane, None)
                return {"id": f.stem, "cwd": cwd, "key": key, "brief": body, "file": _run.TAKEN / f.name, "opts": opts, **({"host_floor": True} if floor or _run.host_only(f.stem, opts, cwd, body, lane) else {})}   # host_slot lets it in by the rule that claimed it
    _set_refuse_why(lane, scan_why)
    return None

REVIEW = "\n\nYou are an independent reviewer and cannot run tests. List only real defects (wrong logic, data loss, leaks) with file and why; skip style. A missing report file is a note, not a reason to drop: the verdict is land, fix or drop on the logic the diff shows, under 20 lines, naming branch and sha. A removed or weakened test of behaviour the code still has is a defect, and so is a cut or move that drops behaviour callers use. End with exactly: VERDICT: land | fix | drop, then one reason."
GENERIC = re.compile(r"(hunt|gaps|audit|slim|sec|perf|edge|docs2?|lint|cover)-.+-(?:[rt]\d+|\d{8})(-cont)*$|rv\d*-")   # swarm.fill dated sweeps and reviews (reviews match too, but never drop to tier 2)
NOCHANGE_OK = re.compile(r"(?i)\b(resolve (?:the )?conflicts?|rebase\b[^\n]*\bonto (?:the )?(?:current )?main)\b")   # brief text whose expected answer can be no-change (intent already on main)
_NEEDS_TOOLS = re.compile(r"(?i)\b(run|test|tests|testing|pytest|unittest|profile|profiler|browse|browser|audit|research|hunt|security|sec|perf|performance|benchmark|measure)\b")
_BASE_REF = re.compile(r"(?<![\w/.-])(main|master)(?![\w/-]|\.(?!\.))")
_REPO = {}   # (cwd, flags): (read at, path); a take() pass asks these for every queued brief
unpinned = set()   # ids of queued briefs whose where: host pin take() dropped: they hold no host slot back and gain no age bonus

def repo_path(cwd, *flags):
    key = str(cwd), flags
    at, v = _REPO.get(key, (0, None))
    if time.time() - at > 60:   # a None answer (not a repo) is cached too: 100 queued briefs in a non-repo cwd cost one git call, not one each
        v = _run.git(cwd, "rev-parse", *flags)
        _REPO[key] = (time.time(), v)
    return v

def public(cwd):
    d = repo_path(cwd, "--path-format=absolute", "--git-common-dir")
    # the repo (a worktree's own repo, not where it is checked out) or, outside git, the folder
    at = d.removesuffix("/.git") if d else os.path.realpath(cwd)
    if any(at == p or at.startswith(p + "/") for p in _run.routing.private_repo_paths(pools.R)): return False   # a repo listed private is never public
    listed = set()
    for r in _run.PUBLIC + _run.SAFE:
        xp = os.path.expanduser(r)
        listed.add(xp if os.path.isabs(xp) else os.path.join(os.path.expanduser(_run.W), xp))
    # listed, or inside a listed folder (film crew repos)
    return any(at == r or at.startswith(r + "/") for r in listed)

def brief_private(body="", opts=None, tid=""):
    if opts and opts.get("privacy") == "private":
        return True
    inherited = bool(tid and _derived.inherited_private(_run.ROOT, tid, body or "", pools.R))
    return inherited or bool(_run.routing.privacy_scan(body or "", pools.R))

def public_brief(cwd, body="", opts=None, tid=""):
    return _memo(("public", cwd, body, _opts_key(opts), tid), _public_brief, cwd, body, opts, tid)

def _public_brief(cwd, body="", opts=None, tid=""):
    return public(cwd) and not brief_private(body, opts, tid)

def public_reason(cwd, body="", opts=None):
    if brief_private(body, opts): return "private marker"
    if not public(cwd): return "non-public repo"
    return ""

def public_start_reason(tid, cwd, body="", opts=None):
    """Why a public-only lane may not start this brief: its own privacy, its repo, or a private source job."""
    return public_reason(cwd, body, opts) or _derived.private_reason(_run.ROOT, tid, body or "", pools.R)

def queue_brief(f, text, hold_running=True):
    cwd = (re.search(r"(?m)^cwd:[ \t]*(\S+)", text) or [None, ""])[1]
    target = _run.rv_target(_run.base(f.stem)) or _run.base(f.stem)
    if cwd and _run.git(cwd, "rev-parse", "--git-dir") and (why := _run.skip_reason(target, cwd, text)) and why.startswith("branch already landed"):
        return False
    stem = pathlib.Path(f).stem
    if hold_running and stem.startswith(("rv", "rv2")) and _run.reviews._RETRY_ROUND.search(stem):
        sibs = _run.reviews.running_review_siblings(stem, cwd or "")
        if sibs:
            _run.note("-", stem, "not queued", f"review still running: {', '.join(sibs[:3])}")
            return False
    text = _run.routing.redact(text, pools.R)
    text = _derived.mark_derived(_run.ROOT, pathlib.Path(f).stem, text, pools.R)
    if _run.routing.privacy_scan(text):
        text = _run.routing.mark_private(text)
    text = settings.unpinned_text(text, pools.R)
    f.write_text(text)
    return True

def _box_first(lane, tid, want, cwd, body, opts, rv, tier, age):
    """A lane whose tool only takes the overflow leaves lane:any work to a lane that can use a box; it takes the job itself when no such lane may take this brief."""
    want = _want(want)
    if want != "any" or not tools.of(pools.R["lanes"].get(lane, {})).box_overflow: return ""
    if opts.get("session") or opts.get("where") == "host" or _run.BOX_FAILS.get(tid, 0) >= 2 or not repo_path(cwd, "--show-toplevel"): return ""
    if _run.host_file_brief({"id": tid, "cwd": cwd, "brief": body, "opts": opts}, None, None, lane) or not _run.boxes_configured(): return ""
    for q in pools.LANES:
        if q == lane or pools.LANES[q][3] <= 0 or tools.of(pools.R["lanes"].get(q, {})).box_overflow or _run.box_block_reason(q): continue
        if pools.active.get(q, 0) >= pools.eff_cap(q) or pools.used_up(pools.R["lanes"].get(q, {}), q) or pools.paid_halted(q): continue   # it cannot start this now: an idle lane does not wait for it
        if not lane_refuses_brief(q, tid, want, cwd, body, opts, rv, tier, age, check_host=False, potential=True, box_nested=True): return "box first"
    return ""


def _api_review_retry(lane_conf, tid, want):
    return want == "any" and not _config.has_checkout(lane_conf) and tid.startswith("rv") and bool(re.search(r"(?:-rq|-retry)+$", tid))


def delivery_brief(lane, tid, want, cwd, body, opts, rv):
    return _memo(("delivery", lane, tid, want, cwd, body, _opts_key(opts), rv), _delivery_brief, lane, tid, want, cwd, body, opts, rv)

def _delivery_brief(lane, tid, want, cwd, body, opts, rv):
    """True when lane's tool may build this public brief in its own remote sandbox: a brief pinned to it, or lane:any work in a repo connected there."""
    want = _want(want)
    M = pools.R["lanes"].get(lane, {}); tool = tools.of(M)
    if not tool.delivers or not M.get("sandbox") or lane not in pools.LANES: return False
    if want not in ("any", lane) or rv or str(tid).startswith("rv") or opts.get("session"): return False
    if not public_brief(cwd, body, opts, tid) or _run.host_only(tid, opts, cwd, body, lane): return False
    if want == lane: return True
    try: return bool(tool.connected(cwd))
    except Exception: return False


def _delivery_ready(lane, tid, want, cwd, body, opts, rv, tier, age):
    """True when lane can start such a build now."""
    return delivery_brief(lane, tid, want, cwd, body, opts, rv) and time.time() >= pools.lane_stops.get(lane, 0) \
        and not lane_refuses_brief(lane, tid, want, cwd, body, opts, False, tier, age, check_host=False)


_delivery_asking = threading.local()

def delivery_first(lane, tid, want, cwd, body, opts, rv, tier, age):
    """The other lane whose remote sandbox should build this brief, because it costs this machine nothing; else an empty string."""
    if delivery_brief(lane, tid, want, cwd, body, opts, rv): return ""
    # A candidate's own checks ask about other lanes (over_go asks the Go lane), which asks this again: the inner ask answers "none".
    asking = vars(_delivery_asking).setdefault("tids", set())
    if tid in asking: return ""
    asking.add(tid)
    try: return next((q for q in pools.LANES if q != lane and _delivery_ready(q, tid, want, cwd, body, opts, rv, tier, age)), "")
    finally: asking.discard(tid)


def lane_refuses_brief(k, tid, want, cwd, body, opts, rv, tier, age, check_host=True, as_pool_member=False, potential=False, box_nested=False):
    want = _want(want)
    if k not in pools.LANES: return "unknown lane"
    M = pools.R["lanes"].get(k, {}); Lk = pools.LANES[k]; tool = tools.of(M); now = time.time()
    if (opts or {}).get("model") and not _model_family_ok(k, opts.get("model")): return "model family"
    if k in _run.tried.get(_run.base(tid), ()) or k in _run.fast_tried.get(_run.base(tid), ()): return "already tried"
    if rv and _run.same_model(tid, k, age): return "same model"
    if kept_pin(want, k): return f"pinned to {want}"
    pinned_only = bool(M.get("pinned_only"))
    if pinned_only and want != k: return "pinned_only lane"
    if want == "any" and not settings.lane(M, "any"): return "any off"
    if M.get("boxes_only") and not potential and not _run.box_candidate(k, dict(id=tid, cwd=cwd, opts=opts, brief=body)): return "no box"
    if Lk[2] and (pw := public_start_reason(tid, cwd, body, opts)): return pw
    if not potential:
        if now < _run.cooling.get(tid, 0): return "cooling"
        if _run.host_wait(tid, opts, cwd, body, k): return "host wait"
        why = repo_block_reason(cwd, rv, *repo_slot(cwd, rv, opts, tid, body), opts, body, tid + ".md")
        if why: return why
        if pools.paid_halted(k): return "paid halt"
        if pools.used_up(M, k): return "quota used up"
        if pools.active.get(k, 0) >= pools.eff_cap(k): return "at cap"
        if sum(pools.active.values()) >= _run.TOTAL: return "fleet full"
        if pools.over_go(k, tid, want, cwd, body, opts, rv, tier, age): return "over twice Go"
        if pools.hold_active(k, now): return "gateway held"
        if check_host and _run.host_hold(k) and tool.checkout and not _run.box_candidate(
                k, dict(id=tid, cwd=cwd, opts=opts, brief=body)): return "host load"
    sbxbrief = bool(opts.get("where") in ("sandbox", "sandbox-or-local") and opts.get("run"))
    go_lane_k = pools.go_plan_lane(k)
    if not potential:
        if tool.plan_stop and not _run.devin_ok(k) and not (sbxbrief and _run.box_available()): return "plan used up"
        if go_lane_k and not pools.go_ok(): return "go gate"
        if _run.plan_used(k) >= 98: return "plan meter"
    if not tool.builds and rv and _run.skip_reason(tid, cwd, body, fresh=False, commit=opts.get("commit", "")): return "skipped"   # a build is not worth the git calls
    if not box_nested and (why := _box_first(k, tid, want, cwd, body, opts, rv, tier, age)): return why
    if _api_review_retry(M, tid, want): return "needs a lane with a checkout"
    if not potential and want == "any" and (q := delivery_first(k, tid, want, cwd, body, opts, rv, tier, age)): return f"left to {q}"
    mine = lane_brief_mine(k, want, tid, cwd, body, opts, rv, tier, age, pinned_only, _run.stuck_s() > 30, prefer_delivery=not potential)[0]
    if wrong_type(M, tid, body, opts, want == k): return {"rv": "review-only lane", "build": "lane takes no reviews"}.get(M["only"], "kind")
    own_false = bool(Lk[0]) and not (settings.lane(M, "reserve") and want != k) and not (pinned_only and want != k)
    if not box_may_take(want, k, sbxbrief): own_false = False
    if not mine and not own_false: return "not pinned to lane"
    if not potential and want in ("any", "free") and age < 120 and _run.routing.is_free_lane(M, k):
        for q in pools.pool_yield_targets(k):
            if not _run.lane_refuses_brief(q, tid, want, cwd, body, opts, rv, tier, age, check_host=check_host):
                return f"share to {q}"
    if not potential and not as_pool_member and left_to_pool(M, tid, want, cwd, body, opts, rv, tier, age): return f"left to pool {settings.lane(M, 'defer_to')}"
    return ""

def small_edit_brief(tool, cwd, body, opts):
    return (not opts.get("where") and not opts.get("run") and cwd not in _run.SHARED and not _NEEDS_TOOLS.search(body)
            and bool(tool.edit_files(body, cwd)))

_RV_RANGE = re.compile(r"commits (\w+\.\.(?:HEAD|[0-9a-f]{7,40})\b)")   # a review whose worktree is gone names the commit itself

_RV_COMMITS = {}   # (repo, commit) -> (read at, sha): every lane thread checks every queued review's named branch on every look
_RV_COMMIT_TTL = 60


def _rv_commit(repo, commit):
    """The commit's full sha when repo has it, else ""; kept 60 s like reviewed_branch_recent."""
    if not repo or not commit or not os.path.isdir(os.path.expanduser(str(repo))): return ""
    p = os.path.expanduser(str(repo)).strip(); c = str(commit).strip(); key = (p, c)
    now = time.time(); hit = _RV_COMMITS.get(key)
    if hit and now - hit[0] <= _RV_COMMIT_TTL: return hit[1]
    got = _git(p, "rev-parse", "-q", "--verify", c + "^{commit}") or ""
    if len(_RV_COMMITS) > 2000: _RV_COMMITS.clear()
    _RV_COMMITS[key] = (now, got)
    return got

def _rv_candidates(cwd, repo):
    """Repos a review's named commit may live in, canonical repo first: the header repo and cwd, the repo behind each worktree, its main checkout."""
    out, seen = [], set()
    def add(p):
        if not p: return
        p = os.path.expanduser(str(p).strip())
        if not p or p in seen: return
        seen.add(p)
        canon = ""
        if os.path.isdir(p):
            common = _git(p, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if common:
                common = common.rstrip("/")
                canon = os.path.realpath(os.path.dirname(common) if os.path.basename(common) == ".git" else common)
            top = _git(p, "rev-parse", "--show-toplevel")
            if top: canon = canon or os.path.realpath(top)
            try: main = _run.main_worktree(p)
            except Exception: main = None
            if main: add_raw(os.path.realpath(main))
        else:
            for anc in list(pathlib.Path(p).parents)[:5]:
                if os.path.isdir(str(anc)) and _git(str(anc), "cat-file", "-t", "HEAD"):
                    c = _git(str(anc), "rev-parse", "--path-format=absolute", "--git-common-dir")
                    if c:
                        c = c.rstrip("/")
                        add_raw(os.path.realpath(os.path.dirname(c) if os.path.basename(c) == ".git" else c))
                    break
            job, work = os.path.basename(p), pathlib.Path(p).parent
            if job and work.name == "work" and _run is not None:
                root = work.parent
                for d in ("done", "queue-merged", "taken", "queue", "queue-parked"):
                    bf = root / d / f"{job}.md"
                    if not bf.exists(): continue
                    try: text = _run._read_brief_cached(bf)[0]
                    except Exception: continue
                    for k in ("repo", "cwd"):
                        m = re.search(rf"(?m)^{k}:\s*(.+?)\s*$", text)
                        if m: add(m.group(1).strip())
                    break
        if canon: add_raw(canon)
        add_raw(os.path.realpath(p) if os.path.isdir(p) else p)
    def add_raw(x):
        if x and x not in out: out.append(x)
    add(repo); add(cwd)
    return out

def _rv_branch_retarget(stem, cwd, body, opts):
    """(cwd, body) of a branch review with no commit header: every lane branch the brief names as its target must resolve in cwd or a candidate repo, else the review cannot start. A candidate that has them becomes cwd. A commits BASE..HEAD review names no branch and is left alone."""
    if not stem.startswith("rv"): return cwd, body
    names = _review_target_branches(body or "")
    if not names: return cwd, body
    if all(_rv_commit(cwd, n) for n in names): return cwd, body
    cands = [r for r in _rv_candidates(cwd, str((opts or {}).get("repo") or "")) if os.path.isdir(r)]
    hit = next((r for r in cands if all(_rv_commit(r, n) for n in names)), "")
    if hit: return hit, body
    if cands: raise AssertionError(f"review branch {names[0]} is not in {(opts or {}).get('repo') or cwd}")
    return cwd, body


def rv_retarget(stem, cwd, body, opts):
    """(cwd, body) of a review: read the named commit from the repo (or worktree's parent repo) that has it when the worktree is gone or elsewhere."""
    if not stem.startswith("rv") or not opts.get("repo") or not opts.get("commit"):
        return _rv_branch_retarget(stem, cwd, body, opts)
    repo_raw, commit = str(opts["repo"]).strip(), str(opts["commit"]).strip()
    here = os.path.isdir(cwd)
    at_here = _rv_commit(cwd, commit) if here else ""
    head = _git(cwd, "rev-parse", "-q", "--verify", "HEAD") if at_here else ""
    same_repo = here and os.path.realpath(cwd) == os.path.realpath(os.path.expanduser(repo_raw))
    if here and at_here and at_here == head and not same_repo:
        return cwd, body   # its live worktree is on the reviewed commit: keep it (review_rebase still runs)
    target = next((r for r in _rv_candidates(cwd, repo_raw) if _rv_commit(r, commit)), "")
    assert target, f"review commit {opts['commit']} is not in {opts['repo']}"
    opts["at"] = _rv_commit(target, commit)
    return target, re.sub(r"(commits \w+\.\.)HEAD", rf"\g<1>{opts['at']}", body)

def subq_diff(cwd, body, most=None):
    ms = _RV_RANGE.findall(body)
    d = _run.git(cwd, "diff", ms[0]) if len(ms) == 1 else None
    return d if d and len(d) <= (most or _run.SUBQ_MAX) else None

def subq_diff_over(cwd, body, most=None):
    m = _RV_RANGE.search(body)
    d = m and _run.git(cwd, "diff", m.group(1))
    return len(d) if d and len(d) > (most or _run.SUBQ_MAX) else 0

def _review_target_branches(text):
    """Lane branches a review brief names as its target: a diff range endpoint or the branch after 'review'."""
    out = []
    for pat in (r"(?i)\breview\s+(?:of\s+)?(?:the\s+)?(lane/[A-Za-z0-9_./-]+)", r"[\w./-]+\.\.\.?(lane/[A-Za-z0-9_./-]+)", r"(lane/[A-Za-z0-9_./-]+)\.\.\.?[\w./-]+"):
        out += [b.rstrip(".,;:)`'\"") for b in re.findall(pat, text or "")]
    return list(dict.fromkeys(out))


def box_branches(text, repo=None, extra=(), strict=True):
    named = list(dict.fromkeys([*_brief.named_branches(text or ""), *extra]))
    revs = _run.sandbox.review_revs(text or "")
    if repo and strict:
        for b in _review_target_branches(text or ""):
            if _run.git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{b}^{{commit}}"): continue
            if any(_rv_commit(c, b) for c in _rv_candidates("", repo)): continue   # it lives in the repo behind this worktree
            raise RuntimeError(f"review branch {b} is not in {repo}")   # fail before the model starts: a box without it could only say the branch is missing
    if repo and revs:
        for r in list(revs):
            if _run.git(repo, "cat-file", "-t", r): continue
            if any(_rv_commit(c, r) for c in _rv_candidates("", repo)): continue   # it lives in the repo behind this worktree
            revs.remove(r)   # a word of prose or a placeholder ('commits BASE..TIP') is no endpoint
            if strict and re.fullmatch(r"[0-9a-f]{7,40}", r):   # strict: a review; a build brief that cites an old range still runs
                raise RuntimeError(f"review endpoint {r} is not in {repo}")   # fail before the model starts: a box without it could only say the endpoint does not exist
    bases = ("main", "master")
    if repo: bases = tuple(b for b in bases if _run.git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{b}"))
    named += [b for b in dict.fromkeys([*local_refs_named(text, repo), *listed_refs(text, repo)]) if b not in named and b not in revs and b not in bases] if repo else []
    return list(dict.fromkeys([*bases, *named, *revs])) if named or revs or _BASE_REF.search(text or "") else named

_REF_GLOB = re.compile(r"refs/heads/([\w./-]*\*)")

def listed_refs(text, repo):
    """Host branches a brief lists by pattern ('git for-each-ref --no-merged=origin/main ... refs/heads/lane/*'): a box holds only the refs it is sent, so without these the listing comes back empty."""
    globs = dict.fromkeys(_REF_GLOB.findall(text or ""))
    if not globs: return []
    asked = re.search(r"--no-merged[= ]([\w./-]+)", text)
    base = next((b for b in ((asked[1], "main", "master") if asked else ()) if _run.git(repo, "rev-parse", "--verify", "-q", b + "^{commit}")), "")
    out = _run.git(repo, "for-each-ref", *([f"--no-merged={base}"] if base else []), "--format=%(refname:short)", *(f"refs/heads/{g}" for g in globs)) or ""
    own = _run.git(repo, "symbolic-ref", "-q", "--short", "HEAD")   # the job's own branch: the box makes it
    return [b for b in out.splitlines() if b != own]

def local_refs_named(text, repo):
    text = text or ""
    names = set((_run.git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/tags", "refs/remotes") or "").splitlines())
    ranged = {w for pair in re.findall(r"([\w./-]*\w)\.{2,3}(\w[\w./-]*)", text) for w in pair}   # in a range even a bare word is a ref
    text = re.sub(r"--no-merged(?:=|\s+)[\w./-]+", " ", text)   # the listing base is not a branch the box needs
    text = re.sub(r"\.{2,3}", " ", text)   # a..b and a...b name two refs
    out = [w for w in dict.fromkeys(x.rstrip(_run.PATH_END) for x in re.findall(r"(?<![\w./-])[\w./-]+", text)) if (w.startswith("refs/") or w in ranged or (w in names and re.search(r"[/\d-]", w))) and _run.git(repo, "rev-parse", "--verify", "-q", w + "^{commit}")]   # a bare word like "test" is prose
    shas = [s for s in dict.fromkeys(re.findall(r"(?<![\w/])[0-9a-f]{7,40}(?!\w)", text)) if _run.git(repo, "cat-file", "-t", s) == "commit"]
    refs = [r for r in ("HEAD", "main", "master", *out) if r == "HEAD" or _run.git(repo, "rev-parse", "--verify", "-q", r + "^{commit}")]
    return out + [s for s in shas if not any(_run.git(repo, "merge-base", s, r) == _run.git(repo, "rev-parse", s) for r in refs)]

_RV_DIFF_RECENT = {}   # (cwd, ranges) -> (read at, no diff): every lane thread asks every queued review's diff on every look
_RV_DIFF_TTL = 60


def rv_no_diff(cwd, body, ref="HEAD"):
    ms = [m.replace("..HEAD", f"..{ref}") for m in _RV_RANGE.findall(body)]
    if not (ms and os.path.isdir(cwd)): return False
    key = (str(cwd), tuple(ms)); now = time.time(); hit = _RV_DIFF_RECENT.get(key)
    if hit and now - hit[0] <= _RV_DIFF_TTL: return hit[1]
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        out = all(subprocess.run(["git", "-C", cwd, "diff", "--quiet", m], capture_output=True, timeout=30, env=env).returncode == 0 for m in ms)
    except subprocess.TimeoutExpired: return False
    if len(_RV_DIFF_RECENT) > 2000: _RV_DIFF_RECENT.clear()
    _RV_DIFF_RECENT[key] = (now, out)
    return out

def queue_order_key(f, tier, priority):
    """Queue order: tier, higher priority first, a waiting review before builds of equal priority, then age."""
    return (tier, -priority, 0 if f.stem.startswith("rv") else 1, f.stat().st_mtime if f.exists() else 0)

def tier_of(f, waiting0=False, text=None):
    try: txt = (text if text is not None else _run._read_brief_cached(f)[0])[:700]
    except OSError: return 1
    if (m := re.search(r"^tier:[ \t]*([012])", txt, re.M)): return int(m[1])
    site, first = _config.site, txt.split("\n", 1)[0]   # tier 0: the operator's first-served desks
    if f.stem.startswith(tuple(site("first_jobs"))) or any(r in first for r in site("first_repos")): return 0
    if GENERIC.match(f.stem) and not f.stem.startswith("rv"): return 2 if waiting0 else 1
    return 1

def priority_of(f, headers=None, default=None):
    try:
        headers = headers if headers is not None else _run._read_brief_cached(f)[1]
        return int(headers.get("priority", headers.get("pri")))
    except (OSError, TypeError, ValueError):
        return (_run.DEFAULT_PRIORITY if default is None and _run is not None else 5 if default is None else default)

def aged_priority(f):
    p = priority_of(f)
    try: old = time.time() - f.stat().st_mtime > 7200 and f.stem not in unpinned and re.search(r"(?m)^where:\s*host\s*$", _run._read_brief_cached(f)[0][:600])
    except OSError: old = False
    return max(p, 8) if old else p
