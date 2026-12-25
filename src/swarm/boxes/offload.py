"""Host load, box choice and the box job path: when a brief goes to a box, which box slot it takes, and how its job, reports and result move. The runner module arrives through configure(); the box providers and job machinery are called directly."""
import contextlib, functools, json, os, pathlib, re, shlex, shutil, subprocess, threading, time, urllib.request
from swarm.core import config as _config, history, pools
from swarm.core.brief import allowed_text, options, parse_headers
from . import agent37, devin, job
_run = None
HOST, BOX_LEFT, BOXED, BOX_FAILS = set(), {}, {}, {}
SSH_DIDS = set()
SBX_LOCK = threading.Lock()
OWN = ("snapshot", "upload size", "bad paths", "uv bootstrap", "Expecting value", "pathspec", "JSONDecode")
def configure(run_module=None):
    global _run, A37_SLOTS
    if run_module is None: return
    _run = run_module
    HOST.clear(); BOX_LEFT.clear(); BOXED.clear(); BOX_FAILS.clear(); SSH_DIDS.clear(); _shippable.clear(); _needs.clear(); live_file_named.cache_clear()
    A37_SLOTS = _A37Slots()
def ssh_did(did):
    return did in SSH_DIDS
def host_reserved():
    n, most = 0, min(int(_run.S.get("host_reserve", 4)), _run.host_jobs_max() - 1)
    for f in _run.QUEUE.glob("*.md"):
        if n >= most: break
        try: n += f.stem not in _run.unpinned and bool(re.search(r"(?m)^where:\s*host\s*$", f.read_text()[:600]))
        except OSError: pass
    return max(0, n)
def host_slot(lane, tid, only=False):
    if _run.host_hold(lane) and not _run.devin_floor(lane, own=1): return False
    keep = 0 if only else host_reserved()
    with pools.lock:
        if len(HOST) >= _run.host_jobs_max() - keep: return False
        HOST.add(tid); return True
def host_wait(tid, opts, cwd="", body=""):
    host_only = opts.get("session") or opts.get("where") == "host" or BOX_FAILS.get(tid, 0) >= 2 or host_file_brief({"id": tid, "cwd": cwd, "brief": body})
    return bool(host_only) and (_run.busy[0] or _run.host_full())
def job_slice():
    pct = int(_run.S.get("host_cpu_pct", (os.cpu_count() or 1) * 50))
    r = subprocess.run(["systemctl", "--user", "set-property", "--runtime", _run.JOB_SLICE, f"CPUQuota={pct}%"], capture_output=True, text=True)
    if r.returncode: _run.note("host", "-", "job CPU ceiling not set", r.stderr.strip()[:160])
_TEST_FILE = re.compile(r"(?<![\w/.-])(?:[\w.-]+/)*test_[\w.-]+\.py\b")
_BIG_SUITE = re.compile(r"(?i)\b(?:whole|entire|full)\s+(?:test\s+)?suite\b|\ball\s+(?:the\s+)?tests\b|\bevery\s+test\b")
_RUN_TESTS = re.compile(r"(?i)\b(?:run|running|rerun|execute)\s+(?:the\s+)?(?:tests|test\s+suite)\b(?![/_-]|\.\w)")
_BARE_PYTEST = re.compile(r"(?i)\b(?:python3?\s+-m\s+pytest|(?:uv\s+run(?:\s+--\S+)*\s+)?pytest)\b")
_NEGATED = re.compile(r"(?i)(?:\b(?:never|not|no|without|avoid|skip|instead of|rather than)\b|\b(?:don'?t|do not)\s+(?:run|execute|use|need|bother)\b)[^.;\n]{0,32}$")
_NOT_NEEDED = re.compile(r"(?i)^[^.;\n]{0,24}\b(?:is|are|should)\s+(?:not|never)\b|^\s*(?:is|are)?\s*(?:not|never)\s+(?:needed|required|necessary)\b")
def _negated(text, pos):
    before = re.split(r"[.;\n!?]", text[:pos])[-1][-48:]
    if _NEGATED.search(before): return True
    return bool(_NOT_NEEDED.search(re.split(r"[.;\n!?]", text[pos:])[0][:48]))
def brief_heavy(task):
    text = (task or {}).get("brief") or ""
    files = {m.group(0).rsplit("/", 1)[-1] for m in _TEST_FILE.finditer(text) if not _negated(text, m.start())}
    if len(files) > 1 or any(not _negated(text, m.start()) for m in _BIG_SUITE.finditer(text)): return "big brief"
    if not files and any(not _negated(text, m.start()) for rx in (_RUN_TESTS, _BARE_PYTEST) for m in rx.finditer(text)): return "big brief"
    return ""
def heavy(lane, task, tree):
    if tree and tree[1]:
        out = _run.git(tree[1], "ls-tree", "-r", "-l", "HEAD") or ""
        if sum(int(c[3]) for c in (l.split() for l in out.splitlines()) if len(c) > 3 and c[3].isdigit()) > pools.R["tick"].get("offload_big_bytes", _run.HEAVY_BYTES): return "big repo"
    if task and (why := brief_heavy(task)): return why
    m = pools.R.get("agent37", {}).get("measured", "")
    p90 = re.search(rf"\b{lane} \d+/(\d+) s", m) or re.search(r"\bdeepseek \d+/(\d+) s", m)
    h = pools.R["tick"].get("offload_heavy_s")
    try: limit = float(h) if h is not None else (int(p90[1]) if p90 else None)
    except (TypeError, ValueError): limit = int(p90[1]) if p90 else None
    if limit and limit > 0 and task and (tid := _run.base(str(task.get("id", "")))):
        if any(len(c) > 5 and _run.base(c[2]) == tid and c[5].endswith("s") and c[5][:-1].isdigit() and int(c[5][:-1]) >= limit for c in _run.status_rows()):
            return "long brief"
    return ""
PATH_END = ".,:;?!”’"
HOME_PATH = re.compile(r"(?:~|/)[^\s'\"`<>|;,()\[\]]+")
HOST_TOOLS = re.compile(r"(?i)(?<![\w/.-])(systemctl|journalctl|tmux|localhost|127\.0\.0\.1|git (?:push|merge|fetch|pull)|origin|gh (?:pr|api|run)|merge into|you own landing|crss [a-z]+|swarm (?:add|status|pulse|drop|deploy|restart|train))\b|(\$HOME)\b")
READ_ONLY = ("rv", "sec-", "hunt-")
SECRET_PATH = re.compile(r"(?i)(^|/)([^/]*secret[^/]*|private|priv_reports|auth\.json|(?!\.sessions/|\.claude/(?:worktrees|skills)/)\.[^/]+|[^/]*(credential|cookie|wallet|token)[^/]*|[^/]*\.(pem|key|env)|[^/]*\.env\.[^/]*)(/|$)")
SECRET_TEXT = re.compile(r"(?i)\b(glpat-|npm_[a-z0-9]{20}|_authToken|machine\s+\S+\s+login|bearer\s+[\w.-]{12})|\bpassword\s+\S|(passw(or)?d|passphrase|pwd|_pass|secret|api[_-]?key|access[_-]?key|private[_-]?key|token(?!s))\w{0,40}[\x22'`]?(\s{0,9}:\s{0,9}\w{1,20})?\s{0,9}[:=]\s{0,9}[\x22']?[^\s\x22',]{6}")
SHIP_MAX = 500_000
_shippable = {}
def box_ships_file(p, orig=None):
    try:
        if (orig or p).is_symlink() or not p.is_file(): return False
        st = p.stat(); key = (str(p), st.st_mtime_ns, st.st_size)
        if key in _shippable: return _shippable[key]
        try: text = p.read_text(encoding="utf-8") if st.st_size <= SHIP_MAX and not SECRET_PATH.search(str(p)) else None
        except UnicodeDecodeError: text = None
        ok = text is not None and _run.scrub(text) == text and not _run.routing.privacy_unsafe(text) and not SECRET_TEXT.search(text)
        if len(_shippable) > 5000: _shippable.clear()
        _shippable[key] = ok; return ok
    except OSError: return False
def read_only_job(tid):
    return _run.base(str(tid or "")).startswith(READ_ONLY)
_needs = {}
def host_need(tid, cwd, body, opts):
    key, now = (tid, hash(body), cwd), time.time()
    if key in _needs and now - _needs[key][1] <= 300: return _needs[key][0]
    if len(_needs) > 2000: _needs.clear()
    why = opts.get("host_why") or ""
    if not why:
        if not read_only_job(tid): why = "changes files"
        elif opts.get("session"): why = "crss session"
        elif m := HOST_TOOLS.search(body): why = f"uses {m[1] or m[2]}"
        elif not _run.git(cwd, "rev-parse", "--show-toplevel"): why = "no git tree"
        elif live := live_file_named(cwd, body, True): why = live
        elif host_file_brief({"id": tid, "cwd": cwd, "brief": body}): why = "names a host path"
        else:
            home = pathlib.Path.home().resolve()
            for orig, p in named_paths(body):
                if (p.is_relative_to(home) and p.parent.is_dir() and not p.exists()) or (not p.is_relative_to(home) and p.exists() and p != pathlib.Path("/tmp") and p.parts[1:2] not in (("usr",), ("bin",), ("dev",))):
                    why = "writes a host path" if p.is_relative_to(home) else "names a host path"; break
    _needs[key] = (why, now); return why
def named_paths(text):
    for raw in HOME_PATH.findall(text or ""):
        orig = pathlib.Path(os.path.expanduser(raw.rstrip(PATH_END)))
        try:
            if orig.is_absolute() and orig != pathlib.Path("/"): yield orig, orig.resolve()
        except (OSError, RuntimeError): continue
def box_ships_report(p, orig=None):
    try:
        if (orig or p).is_symlink() or p.suffix != ".md" or not p.is_file(): return False
        top = _run.git(p.parent, "rev-parse", "--show-toplevel")
        return bool(top) and pathlib.Path(top).resolve() / "done" == p.parent
    except OSError: return False
def done_reports_named(text, read_only=False):
    out, seen, home = [], set(), pathlib.Path.home().resolve()
    for orig, p in named_paths(text):
        if p in seen or not (box_ships_report(p, orig) or (read_only and p.is_relative_to(home) and box_ships_file(p, orig))): continue
        seen.add(p); out.append(str(p))
    return out
BOX_REPORTS = "/tmp/swarm-reports"
def box_report(hp):
    return BOX_REPORTS + str(hp)
def box_brief(text, files):
    def sub(m):
        raw = m[0].rstrip(PATH_END)
        try: p = str(pathlib.Path(os.path.expanduser(raw)).resolve())
        except (OSError, RuntimeError): return m[0]
        return box_report(p) + m[0][len(raw):] if p in files else m[0]
    return HOME_PATH.sub(sub, text or "") if files else text
HOST_SAID = re.compile(r"(?im)(?:^|[.;:]\s+)where:\s*host\b")
REF_READS = re.compile(r"(?i)(?<![\w/.-])(git (?:for-each-ref|show-ref|ls-remote)|git branch\b(?![ ]\w)|git tag\b(?![ ]\w)|rev-list --all|git log --all|git stash list)\b")
_REF_GLOB_CARRY = re.compile(r"refs/heads/[\w./-]*\*")
_CODE_USE = r"""(?i)\bsame(?::[^\n]*?)? NAME (?:lines|text)\b|\bsame (?:state )?keys in NAME|\b(?:nor|never reach) (?:[\w ./-]+, )*NAME|\bdirect [`"]*NAME|NAME[`"]* (?:readers?|writers?|parsers?|parsing|literals?)\b|\bhardcode[sd]? (?:[`"]*[\w.]+[`"]*,? (?:or |and )?)*?[`"]*NAME|"NAME"(?=`?(?:,? (?:and |or )?`?"[\w.]+"`?)*,? (?:filename )?(?:literals?|strings)\b)"""   # plainly about code; any other wording needs the file
@functools.lru_cache(maxsize=2048)
def live_file_named(cwd, body, dirs=False):
    marks = PATH_END.replace(".", "") + "`'\"()*"
    words = dict.fromkeys(x.lstrip(marks).rstrip(marks + ".").removeprefix("./") for x in allowed_text(body).split())
    def there(w):
        try: return getattr(pathlib.Path(cwd or "/nowhere") / w, "exists" if dirs else "is_file")()
        except OSError: return False
    here = [w for w in words if ("." in w or "/" in w) and not w.startswith(("/", "~", "-", "..", ".git", ".venv")) and len(w) < 200 and there(w) and (dirs or "/" in w or not w.endswith((".tsv", ".db", ".txt", ".json")) or not there("src/swarm/boxes/offload.py") or re.search(rf"(?<!\w){re.escape(w)}(?!\w)", re.sub(_CODE_USE.replace("NAME", re.escape(w)), " ", allowed_text(body))))]
    if not here or not _run.git(cwd, "rev-parse", "--show-toplevel"): return ""
    return next((f"names {w}, which git does not hold" for w in here if not _run.git(cwd, "ls-files", "--", w)), "")
def host_file_brief(task, tree=None, home=None):
    body = task.get("brief") or ""
    if REF_READS.search(body) and not _REF_GLOB_CARRY.search(body): return True
    if HOST_SAID.search(body) or (not _run.base(str(task.get("id") or "")).startswith("rv") and live_file_named(task.get("cwd") or "", body)): return True
    read_only = read_only_job(task.get("id"))
    try: home = pathlib.Path(home or pathlib.Path.home()).expanduser().resolve()
    except OSError: return False
    top = (tree[0] if tree else "") or (_run.git(task.get("cwd") or "", "rev-parse", "--show-toplevel") if task.get("cwd") else "")
    for orig, p in named_paths(task.get("brief")):
        if not p.is_relative_to(home) or not p.exists(): continue
        if p.is_file() and top and _run.git(top, "ls-files", "--error-unmatch", "--", str(p)): continue
        if box_ships_report(p, orig) or (read_only and box_ships_file(p, orig)): continue
        return True
    return False
def box_available():
    """An SSH box or Agent37 can take a job now (SSH host configured and reachable, or Agent37 ready)."""
    return _run.sandbox_ssh.available() or agent37.available()
def box_slot_free():
    ssh = _run.sandbox_ssh
    return (ssh.available() and ssh.slot_free()) or (agent37.available() and A37_SLOTS.free())
def offload_why(lane, task=None, tree=None):
    if pools.R["lanes"].get(lane, {}).get("via_gateway") or not box_available(): return ""
    if task and host_file_brief(task, tree): return ""
    if pools.R["lanes"].get(lane, {}).get("boxes_only"): return "boxes-only lane"
    limit = pools.R["tick"].get("offload_load")
    if limit is None: limit = (os.cpu_count() or 1) * float(pools.R["tick"].get("offload_load_frac", 0.5))
    if os.getloadavg()[0] > limit: return "load"
    if len(HOST) >= min(pools.R["tick"].get("offload_jobs", 5), _run.host_jobs_max()): return "host jobs"
    return (heavy(lane, task, tree) or ("ssh slot free" if ssh_first(lane, task, tree) else "")) if task else ""
class SshBusy(Exception): """A job sent to the box only for its free slot found it taken or unreachable: it stays on the host."""
def ssh_first(lane, task, tree):
    """The flat-cost SSH box has a free slot and this opencode job may run there."""
    ssh, L = _run.sandbox_ssh, pools.R["lanes"].get(lane, {})
    if L.get("tool") != "opencode" or ("key" in L and not _run.offload_key(lane)) or not (ssh.available() and ssh.slot_free()): return False
    return bool(tree and tree[1] and ssh.allowed(tree[1])) and not _run.brief_private(task.get("brief", ""), task.get("opts") or {})
def box_guards(lane):
    L = pools.R["lanes"].get(lane, {})
    return bool(not ("key" in L and not _run.offload_key(lane)) and pools.LANES[lane][0] and box_available() and box_slot_free())
def to_any(f):
    f.write_text(re.sub(r"(?m)^lane:.*$", "lane: any", _run._read_brief_cached(f)[0], count=1))
    _run._invalidate_brief_cache(f)
def give_back(task, lane, cool=120):
    L = pools.R["lanes"].get(lane, {})
    if "pool" in L:
        gw, now = L["gateway"], time.time()
        st = pools.starts.get(gw); cur = _run.reset_window(L.get("reset", "daily"), now)[0]
        if st and st[0] == cur: st[1] = max(0.0, st[1] - _run.window_of(L, now)["price_mult"]); pools.save_pauses()
    _run.cooling[task["id"]] = time.time() + cool
    try: _run.running.remove(task["key"])
    except ValueError: pass
    _run.move(task["file"], _run.QUEUE)
def box_take(lane, cool=120):
    if not box_guards(lane): return None
    task = _run.take(lane, box=True)
    if not task: return None
    top = _run.git(task["cwd"], "rev-parse", "--show-toplevel")
    why = top and offload_why(lane, task, (top, top, None, None))
    if not why:
        if task: give_back(task, lane, cool)
        return None
    task["box_only"] = True; task["ssh_only"] = why == "ssh slot free"; return task
def host_busy():
    avail = _run.mem_avail() or 0; load = os.getloadavg()[0]; high, low = _run.load_limits()
    stop = load > high or avail < 4_000_000
    with pools.lock:
        held = stop or (_run.busy[0] and load > low)
        if held != _run.busy[0]:
            _run.busy[0] = held
            _run.note("host", "-", "start hold: high load" if held else "load ok, starts resumed", f"load {load:.0f}")
    return held
def live_ok(lane):
    f = _run.ROOT / "live" / lane
    return f.exists() and time.time() - f.stat().st_mtime < 2400
DEVIN_QUOTA, DEVIN_CLAUDE_QUOTA = "devin_quota.json", "devin_claude_quota.json"
DEVIN_LINE_QUOTA = re.compile(r"out[_ -]of[_ -]quota|billing[_ -]restricted|(?:daily )?usage quota has been exhausted|quota has been exhausted", re.I)
def devin_ok(lane=None):
    lane = lane or "devin"; L = pools.R["lanes"].get(lane) or {}; now = time.time()
    if live_ok("devin") or (lane != "devin" and live_ok(lane)): return True
    marker = DEVIN_CLAUDE_QUOTA if L.get("gateway") == "devinclaude" else DEVIN_QUOTA
    try: at = float(json.loads((_run.ROOT / marker).read_text()).get("at") or 0)
    except (OSError, ValueError, TypeError): at = 0
    if at:
        if now < _run.routing.next_window_reset(next((w for w in _run.lane_windows("devin", pools.R["lanes"].get("devin")) if w["kind"] == "daily"), {"kind": "daily", "resets": "09:00Z"}), at): return False
        try: (_run.ROOT / marker).unlink()
        except OSError: pass
        return True
    if str(L.get("model") or "").startswith("swe-2-1"): return True
    try: lines = [l for l in (_run.ROOT / "METERS.md").read_text().splitlines() if l.startswith("devin ")]
    except OSError: return True
    if not lines: return True
    m = _run.meter_line(lines[-1], now)
    if m is None or _run.meter_stale(m, now, _run.lane_windows("devin", pools.R["lanes"].get("devin"))): return True
    if DEVIN_LINE_QUOTA.search(m["line"]): return False
    daily = m["used"].get("daily"); return daily is None or daily < pools.R["tick"]["devin_stop_pct"]
def box_urgent(task):
    """Reviews and briefs of priority 8 up take the next free box first; no slot is kept for them."""
    o = task.get("opts") or {}
    try: pri = int(o.get("priority") or 5)
    except (TypeError, ValueError): pri = 5
    return task["id"].startswith("rv") or pri >= 8
class _A37Slots:
    def __init__(self):
        self.cv, self.held, self.waiters, self.seq = threading.Condition(), 0, [], 0
    def _max(self):
        return max(0, int(pools.R.get("agent37", {}).get("pool_max", agent37.cfg("pool_max"))))
    def free(self):
        return self.held < self._max()
    def acquire(self, blocking=True, urgent=False):
        with self.cv:
            me = None
            try:
                while True:
                    if self.held < self._max() and (not self.waiters or (me is not None and me == min(self.waiters))):
                        self.held += 1; self._show(); return True
                    if not blocking: return False
                    if me is None:
                        self.seq += 1; me = (0 if urgent else 1, self.seq); self.waiters.append(me)
                    self.cv.wait(1)
            finally:   # also when a bad pool_max raises: a dead entry would block everyone behind it
                if me is not None: self.waiters.remove(me)
    def release(self):
        with self.cv:
            if self.held: self.held -= 1
            self._show(); self.cv.notify_all()
    def _show(self):
        try: (_run.ROOT / "live" / "a37_busy").write_text(f"{self.held}/{self._max()}")
        except OSError: pass
    def adopt(self):
        """Count a box a job already runs on, whatever the limit says."""
        with self.cv: self.held += 1; self._show()
    @contextlib.contextmanager
    def hold(self, urgent=False, held=False):
        if not held: self.acquire(urgent=urgent)
        try: yield self
        finally: self.release()
A37_SLOTS = _A37Slots()
def ship_done_reports(did, task, brief=None, backend=None):
    backend = backend or agent37
    files = task.get("box_files")
    if files is None: files = done_reports_named(brief if brief is not None else task.get("brief", ""))
    def drs_ok(cmd, what, name):
        _, out = backend.drs(did, cmd, 60)
        if (out or "").strip() != "ok": raise RuntimeError(f"done report did not reach the box: {what}: {(out or '').strip()[:40]}: {name}")
    for hp in files:
        try: data = pathlib.Path(hp).read_bytes()
        except OSError as e: raise RuntimeError(f"done report unreadable: {hp}: {e}") from None
        dst = box_report(hp); q, qd = shlex.quote(dst), shlex.quote(os.path.dirname(dst)); bn = os.path.basename(hp)
        drs_ok(f"mkdir -p {qd} 2>&1 && echo '<<<ok>>>' || echo \"<<<no $(id -un)>>>\"", "mkdir", bn)
        if not backend.put(did, dst, data): raise RuntimeError(f"done report did not reach the box: upload: {bn}")
        if task.get("box_files") is None and hp in str((task.get("opts") or {}).get("run") or ""):
            drs_ok(f"mkdir -p {shlex.quote(os.path.dirname(hp))} 2>&1 && cp {q} {shlex.quote(hp)} && echo '<<<ok>>>' || echo '<<<no>>>'", "run: names a path this box cannot hold", bn)
def _put_key(did):
    if not agent37.put(did, agent37.KEY_FILE, _run.api_key().encode()): raise RuntimeError("the model key did not reach the box")
PROBE_WAIT_S = 20   # between the looks at a box whose job outlived its runner
def _box_file(tid): return _run.ROOT / "live" / f"{tid}.box.json"
def _save_box(lane, task, did, t0, st):
    """Record the detached box job the moment before it starts, so the next runner finds it; no key and no command goes in."""
    if pools.STOPPING[0]: raise RuntimeError("runner is stopping")
    st["run"] = {**st["run"], "installed": _run.scrub(st["run"]["installed"])}
    rec = dict(st, lane=lane, did=did, t0=t0, t_start=task.get("t_start") or t0, model=task.get("model_eff"), variant=task.get("variant_eff"), start=task.get("start"), box_only=bool(task.get("box_only")), tier=int(task.get("_tier", 0) or 0))
    p = _box_file(task["id"]); p.parent.mkdir(exist_ok=True); tmp = p.with_suffix(".tmp"); tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f: json.dump(rec, f)
    os.replace(tmp, p)
def box_record(tid):
    """The record of a box job a stopped runner left behind, or None."""
    try: rec = json.loads(_box_file(tid).read_text())
    except (OSError, ValueError): return None
    return rec if isinstance(rec, dict) and all(rec.get(k) for k in ("lane", "did", "bg", "end", "run", "t0", "t_start")) else None
def _box_records():
    return {t: r for f in (_run.ROOT / "live").glob("*.box.json") if (r := box_record(t := f.name[:-len(".box.json")]))}
def attach_boxes():
    """Boxes that may still run a recorded job: agent37._load() keeps them out of the pool."""
    return {r["did"] for r in _box_records().values()}
def _drop_box(tid, did, delete=True):
    _box_file(tid).unlink(missing_ok=True)
    try: (agent37.delete if delete else agent37.release)(did)
    except Exception: pass
def _free_box(tid, did): _drop_box(tid, did, True)
def reattach_boxes():
    """After a restart: each recorded box job gets its slots back at once and a thread that waits for it like the worker that started it."""
    for tid, rec in _box_records().items():
        f, lane = _run.TAKEN / f"{tid}.md", rec["lane"]
        if not f.exists(): _free_box(tid, rec["did"]); continue   # cancelled, finished or queued again meanwhile
        task = {"id": tid, "file": f, "t_start": rec["t_start"]}
        try:
            headers, brief = parse_headers(f.read_text()); opts = options(headers); cwd = headers["cwd"]; pools.LANES[lane]
            task.update(cwd=cwd, brief=brief, opts=opts, key=_run.repo_slot(cwd, tid.startswith("rv"), opts, tid)[1])
        except Exception as e:
            _run.note(lane, tid, "reattach failed", f"{type(e).__name__}: {e}"[:120]); _free_box(tid, rec["did"]); _run.restart_row(lane, task, None); continue
        opts.pop("media", None)   # made before the box run
        if tid.startswith("rv") and rec.get("start"): opts["at"] = rec["start"]
        if rec.get("box_only"): task["box_only"] = True
        if rec.get("tier"): task["_tier"] = rec["tier"]
        with pools.lock: pools.active[lane] += 1; _run.running.append(task["key"])
        A37_SLOTS.adopt(); rec["slot"] = True; BOXED[tid] = rec["did"]
        threading.Thread(target=_reattach, args=(lane, task, rec)).start()
def _reattach(lane, task, rec):
    """Take over one recorded box job: wait for it, or collect what it left; a box that does not know it gives the brief back."""
    tid, did, state = task["id"], rec["did"], "box unreachable"
    def let_go():   # the job never reached sandbox_once, which frees all of this itself
        if rec.pop("slot", None): _free_box(tid, did); A37_SLOTS.release()
        BOXED.pop(tid, None)
    for i in range(3):
        if pools.STOPPING[0]: return
        try: state = agent37.bg_state(did, rec["bg"]); break
        except Exception as e:
            if i == 2: _run.note(lane, tid, "reattach failed", _run.scrub(str(e))[:120])
            else: time.sleep(PROBE_WAIT_S)
    if pools.STOPPING[0]: return
    if state not in ("running", "done", "dead"):
        let_go(); _run._release(lane, task); _run.restart_row(lane, task, None); return
    if state == "dead": rec.update(dead=True, end=1)   # no result will come: collect its commits now, like a timeout
    _run.note(lane, tid, "reattached", did, state); task["_attach"] = rec
    end, got, log = _run._observe(lane, task); HOST.discard(tid)
    if pools.STOPPING[0]: return
    let_go(); _run._finish(lane, task, end, got, log, rec["t_start"])
def sandbox_once(lane, task, tree, log, fresh, timeout=None, only=None, branches=()):
    o = task["opts"]; att = task.pop("_attach", None); only = ["agent37"] if att else only or (["agent37"] if lane != "devin" else None)
    if not task.pop("_tier_resume", False) and not att: _run.reset_tree(tree[1], task.get("start") or tree[3])
    paths = o.get("paths", "")
    carried = [p for p in (_run.git(tree[1], "diff", "--name-only", "-z", f"{tree[3]}..HEAD") or "").split("\0") if p] if paths else []
    to_ssh = _run.sandbox_ssh.available() and _run.sandbox_ssh.allowed(tree[1]) and not _run.brief_private(task.get("brief", ""), o)   # BOX.md: what may run there
    ssh_only = o.get("ssh_only")   # never spills onto a billed or cloud box
    if att: order = ["agent37"]
    elif ssh_only: order = ["ssh"] if to_ssh else []
    else:
        base_order = list(only or pools.R["sandbox"].get("provider", []))
        cands = []
        if to_ssh and ("agent37" in base_order or "ssh" in base_order): cands.append("ssh")   # flat-cost box first, Agent37 billed after
        cands += base_order
        order = []
        for p in dict.fromkeys(cands):
            if p == "ssh":
                if to_ssh: order.append(p)
            elif p == "agent37":
                if agent37.available(): order.append(p)
            elif devin_ok():
                order.append(p)
        if not order:
            raise RuntimeError(f"no sandbox provider: devin at its stop, agent37 unavailable ({agent37.HALT[0] or 'no key or low balance'}), ssh unreachable or unset")
    task.pop("box_refs", None); task.pop("box_moves", None); got = None if _run.base(task["id"]).startswith("rv") else {}; prepared = None
    ran = False
    started = [False]   # set once the job's command is about to run: after that no second provider runs it
    def starting(put_key):
        def before_run():
            if put_key: put_key()
            started[0] = True
        return before_run
    for i, p in enumerate(order):
        if got: got.clear()
        held = False; left = False; box_cleanup = None
        if p == "ssh":
            if not _run.sandbox_ssh.take_slot(): continue
            held = True
        try:
            _run.write_settings(lane, task, task.get("model_eff"), task.get("variant_eff", (pools.R["lanes"].get(lane) or {}).get("variant")), "agent37" if p == "ssh" else p)
            backend = agent37 if p == "agent37" else _run.sandbox_ssh if p == "ssh" else devin
            if not att: prepared = job.prepare(tree[1], backend, paths, carried, branches, load_stop=_run.S.get("load_stop", os.cpu_count()) if p in ("agent37", "ssh") else None, other_running=lambda: sum(pools.active.values()) > 1)
            if p == "ssh":
                did = _run.sandbox_ssh.create(task["id"], env=o.get("env"))
                BOXED[task["id"]] = task["box_id"] = did; SSH_DIDS.add(did)
                try:
                    ship_done_reports(did, task, backend=_run.sandbox_ssh)
                    rc, text, patch, files = job.run_job(did, task["id"], tree[1], o["run"], o.get("collect", ""), timeout or pools.R["sandbox"]["run_timeout_s"], paths, backend=_run.sandbox_ssh, branches=branches, env=o.get("env"), extra_paths=carried, lane_refs=got, snapshot=prepared, before_run=starting((lambda: _run.sandbox_ssh.put(did, agent37.KEY_FILE, _run.api_key().encode())) if o.get("box_key") else None))
                finally:
                    _run.sandbox_ssh.cleanup(did)   # per-job dirs are always removed from the shared box
            else:
                with SBX_LOCK if p == "devin" else A37_SLOTS.hold(box_urgent(task), bool(att and att.pop("slot", None))):
                    if att:
                        did, t0, reused = att["did"], att["t0"], False; btype = agent37.BTYPE.get(did, "vm"); kw = dict(backend=agent37, branches=branches, attach=att)
                    elif p == "devin":
                        did = devin.pick(_run.ROOT / "sandboxes.txt", pools.R["sandbox"]["host_repo"], fresh); kw = {"before_run": starting(None)}
                    else:
                        btype = agent37.box_type(task["id"], task.get("brief", ""), o.get("run")); t0 = time.time(); reused = (not fresh) and bool(agent37.POOL)
                        did = agent37.create(task["id"], fresh=fresh or bool(o.get("env")), env=o.get("env"), btype=btype, repo=agent37.repo_key(tree[1]), private=not _run.public_brief(tree[1], task.get("brief", ""), o), public_only=bool(pools.LANES[lane][2])); reused = reused and agent37.USES.get(did, 1) > 1
                        kw = dict(backend=agent37, branches=branches, env=o.get("env"), before_run=starting((lambda: _put_key(did)) if o.get("box_key") else None), on_start=lambda st: _save_box(lane, task, did, t0, st))
                    BOXED[task["id"]] = task["box_id"] = did; done = False
                    try:
                        if p == "agent37" and not att: ship_done_reports(did, task)
                        rc, text, patch, files = job.run_job(did, task["id"], tree[1], o["run"], o.get("collect", ""), (timeout or pools.R["sandbox"]["run_timeout_s"]) if p == "agent37" else pools.R["sandbox"]["run_timeout_s"], paths, extra_paths=carried, lane_refs=got, snapshot=prepared, **kw)
                        if p == "agent37": _run.sandbox_a37.watch(task["id"], time.time() - t0, reused, getattr(agent37, "last_boot", 0), None, agent37.BTYPE.get(did, btype))
                        done = True
                    except BaseException:
                        if p == "agent37" and not _left_running(task["id"]): _drop_box(task["id"], did, True)
                        raise
                    if p == "agent37":
                        left = _left_running(task["id"])
                        if not left: box_cleanup = lambda tb=task["id"], d=did, env=bool(o.get("env")): _drop_box(tb, d, delete=env)
            if p == "agent37" and left: return "stopped", "-", log.name
            ran = True
            break
        except Exception as e:
            if prepared: prepared["snap"].cleanup()
            task.pop("box_id", None)
            if not pools.STOPPING[0]: BOXED.pop(task["id"], None)
            if ssh_only and not started[0]: raise SshBusy(str(e)) from None
            if started[0] or i == len(order) - 1: raise
            _run.note(lane, task["id"], f"sandbox {p} failed, trying {order[i + 1]}", str(e)[:120])
        finally:
            if held: _run.sandbox_ssh.release_slot()
    if not ran: raise (SshBusy if ssh_only else RuntimeError)("no sandbox provider: no free slot")
    try:
        text = _run.scrub(text)
        secrets = [v for v in (o.get("env") or {}).values() if v] + _run.key_forms([lane]); pb = patch if isinstance(patch, bytes) else patch.encode()
        if any(s.encode() in pb or s.encode() in (files or b"") for s in secrets): raise RuntimeError("key in box result")
        kept, lost, moves = job.park_refs(tree[1], task["id"], got or {}, secrets)
        adopted = bool(got and (rc != 0 or job.own_worth(tree[1], got)) and job.adopt_own(tree[1], task["id"], got))
        if got: job.drop_own(tree[1], task["id"])
        if got and got.get("warn"): _run.note(lane, task["id"], got["warn"])
        if kept: _run.note(lane, task["id"], "box branches parked", ", ".join(kept))
        if lost: _run.note(lane, task["id"], "box branches NOT brought back", "; ".join(lost)[:400])
        refs_log = "".join(f"box branches {k}: {', '.join(v)}\n" for k, v in ((f"parked at refs/swarm-box/{task['id']}/", kept), ("NOT brought back", lost)) if v)
        body = f"sandbox {p} {did} rc={rc}\n{refs_log}{text}"; log.write_text(body)
        if rc != 0 or task.get("keep"):
            log.with_suffix(".box.log").write_text(body)
            task["tail"] = next((l.strip() for l in reversed(re.sub(r"\x1b\[[0-9;]*m", "", text).splitlines()) if l.strip()), "")[:160]
        if patch.strip():
            (_run.OUT / f"{task['id']}.patch").write_bytes(pb)
            if not adopted:
                for flags in (["--binary", "--index"], ["--binary", "--3way"], ["--binary", "--reject"]):
                    r = subprocess.run(["git", "-C", tree[1], "apply", *flags, "-"], input=patch, capture_output=True)
                    if r.returncode == 0: break
                    _run.note(lane, task["id"], f"patch apply {' '.join(flags)} failed", r.stderr.decode(errors="replace")[:300])
                else: raise RuntimeError("patch did not apply: " + r.stderr.decode(errors="replace")[:200])
        if files:
            (_run.OUT / f"{task['id']}.files").mkdir(exist_ok=True)
            subprocess.run(["tar", "xzf", "-", "-C", str(_run.OUT / f"{task['id']}.files")], input=files, check=True, capture_output=True)
        if _run.git(tree[1], "status", "--porcelain"): _run.commit_all(tree[1], task, f"sandbox result of {task['id']}")
        _run.note(lane, task["id"], "sandbox", p, did, f"rc={rc}")
        state = f"fail rc={rc}" if rc != 0 else "fail box-branches" if lost else "ok"
        if state == "ok" and kept: task["box_refs"], task["box_moves"] = kept, moves
        if lost and rc == 0: task["tail"] = ("branches not brought back: " + "; ".join(lost))[:160]
        if rc != 0 and _run.model_tool_run(task, lane):
            if _run.quota_check(task, lane, text, rc, task.get("model_eff") or (pools.LANES.get(lane) or (None,))[0] or (pools.R["lanes"].get(lane) or {}).get("model")): state = "quota"
        if task.get("keep") and (state != "ok" or (_run.git(tree[1], "rev-parse", "HEAD") == task.get("start") and not _run.git(tree[1], "status", "--porcelain"))):
            return state, "kept", log.name
        return state, _run.receipt(task, tree, lane, state), log.name
    finally:
        if box_cleanup: box_cleanup()
def _left_running(tid):
    """The runner is stopping and this job is on record: box, job and record stay for the next runner."""
    return pools.STOPPING[0] and _box_file(tid).exists()
def sandbox_run(lane, task, tree, cwd):
    o = task.get("opts", {}); where = o.get("where")
    if where not in ("sandbox", "sandbox-or-local") or not o.get("run") or not tree: return None
    log = _run.OUT / f"{task['id']}.{lane}.log"; err = ""
    for fresh in (False, True):
        try:
            return sandbox_once(lane, task, tree, log, fresh, branches=_run.box_branches(task.get("brief", ""), tree[1] if tree else task.get("cwd"), strict=_run.base(task["id"]).startswith("rv")))
        except Exception as e:
            if _run.cancel_requested(task["id"]): return "cancelled", "-", log.name
            if pools.STOPPING[0]: return "stopped", "-", log.name
            err = _run.scrub(str(e))[:300]
            if "already exists in working directory" in err:
                _run.note(lane, task["id"], "sandbox FAILED (patch conflict, not retried)", err)
                task["no_retry"] = True; return "fail sandbox", "no-run", log.name
            _run.note(lane, task["id"], "sandbox error" + (" (fresh sandbox failed too)" if fresh else " (retrying on a fresh sandbox)"), err)
    if where == "sandbox-or-local": _run.note(lane, task["id"], "sandbox failed, running local (sandbox-or-local)", err); task["host_reason"] = "box fallback"; return None
    if any(k in err for k in OWN) and not task["id"].endswith("-retry"):
        hint = "own-code error: patch boxes/job.py or this brief (paths:/run:) before this retry runs"
        keep = "".join(f"{k}: {o[k]}\n" for k in ("output", "check", "review", "worktree", "branch", "campaign", "session", "privacy", "media") if o.get(k))
        extra = "".join(f"{k}: {o[k]}\n" for k in ("paths", "collect") if o.get(k))
        _run.queue_brief(_run.QUEUE / f"{task['id']}-retry.md", f"cwd: {task['cwd']}\nlane: {lane}\n{_run.spawn_by_line(task)}{keep}where: sandbox\nrun: {o['run']}\n{extra}{task['brief']}\nPrevious attempt failed: {err}\nFix hint: {hint}\n")
        _run.note(lane, task["id"], "sandbox own-code error: requeued as -retry", err)
    else:
        _run.note(lane, task["id"], "sandbox FAILED (no host run)", err)
        _run.recipient.run_notice(["python3", _run.BUS, "post", "--idempotency-key", f"sbxfail-{task['id']}", "--sender", "swarm-ops-1216", "--recipient", _config.site("launcher"), "--kind", "report",
                        "--summary", f"swarm sandbox job {task['id']} failed twice, not run on host: {err[:200]}"], capture_output=True, cwd=_config.site_path("bus").parents[1] if _config.site("bus") else None)
    log.write_text(f"sandbox failed: {_run.scrub(err)}\n"); return "fail sandbox", "no-run", log.name
def stream_error(log, size, model, last_grow):
    if not model or time.time() - last_grow < _run.STREAM_QUIET_S: return False
    try:
        with open(log, "rb") as f:
            f.seek(max(0, size - 8192)); tail = f.read(8192).decode(errors="replace")
    except OSError: return False
    lines = [line for line in tail.splitlines() if line.strip()]
    if not lines or not _run.OC_STREAM_ERR.search(lines[-1]) or not (m := _run.OC_MODEL.search(lines[-1])): return False
    pid, _, mid = str(model).partition("/")
    return (not pid or m[1].strip('"\'').lower() == pid.lower()) and (not mid or m[2].strip('"\'').lower() == mid.lower())
def keep_box_log(log):
    try:
        text = log.read_text(errors="replace") if log.exists() else ""
        if text.startswith("sandbox "): log.with_suffix(".box.log").write_text(text)
    except OSError: pass
LAND_BOX_NOTE = ("\nThis run is on a remote box whose git copy is thrown away when it ends, so a merge made here never reaches the host. "
                 "Prepare a branch only: commit your work on this job's own branch and never merge into main/master or report a merge as landed.\n")
def box_land_note(tid):
    return LAND_BOX_NOTE if _run.base(tid).startswith("land-") else ""
def offload(lane, task, tree, brief, limit, fresh=False):
    L = pools.R["lanes"].get(lane, {}); _run.zdr_guard(L)
    def host(reason):
        task["host_reason"] = ("pinned where:host" if task.get("opts", {}).get("where") == "host"
                               else "box fallback" if BOX_FAILS.get(task["id"]) or task.get("host_reason") == "box fallback" else reason)
    keyed = "key" in L; model = pools.LANES[lane][0]; att = task.pop("_attach", None); why = "reattached after a restart"
    if not att:
        if L.get("via_gateway") or (keyed and not _run.offload_key(lane)) or not model: return host("lane cannot run on box")
        if time.time() < pools.paused.get("agent37", 0) and not (_run.sandbox_ssh.available() and _run.sandbox_ssh.slot_free()): return host("other: box pool held")
        if not (tree and _run.git(tree[1], "rev-parse", "HEAD")): return host("other: no git tree")
        if not box_available(): return host("other: boxes unavailable")
        if BOX_FAILS.get(task["id"], 0) >= 2: return host("box fallback")
        if task.get("opts", {}).get("where") == "host": return host("pinned where:host")
        why = "box only" if task.get("box_only") else offload_why(lane, task, tree)
        if not why: return host("brief names host path" if host_file_brief(task, tree) else "offload not triggered")
        if not box_slot_free(): return host("other: no box slot")
    brief = "\n".join(l for l in brief.splitlines() if "swarm search QUERY" not in l)
    task["host_reason"] = "box fallback"
    tier_plans = pools.tier_plan(L, task); tier_i = int(task.get("_tier", 0) or 0); keep_tier = bool(task.pop("_tier_resume", False))
    ta = tier_plans[tier_i] if tier_i < len(tier_plans) else None
    model, variant = (ta["model"], task.get("opts", {}).get("variant") or L.get("variant")) if ta else pools.pool_model(L, task.get("opts", {})); env = None
    if att: model, variant = att["model"] or model, att["variant"]
    task["model_eff"] = model
    log = _run.OUT / f"{task['id']}.{lane}.log"; box_text = ""
    def box_quota_line():
        lines = [ln for ln in _run.provider_error_lines(box_text, lane, model) if _run.QUOTA.search(ln) or _run.CONCURRENCY.search(ln)]
        if not lines and "Free usage limit reached" in (fin := _run.final_process_error(box_text)): lines = [ln for ln in fin.splitlines() if "Free usage limit reached" in ln] or ["Free usage limit reached"]
        return lines[0] if lines else ""
    def hold_lane_for_quota(qline):
        task["quota_line"] = qline; _run.quota_hold(lane, task, qline, "box quota", box=True)
    no_fb = object(); no_fresh = object()
    def retry_fresh(why):
        if fresh or task.get("no_retry"): return no_fresh
        BOX_FAILS[task["id"]] = BOX_FAILS.get(task["id"], 0) + 1
        _run.note(lane, task["id"], why)
        return offload(lane, task, tree, brief, limit, fresh=True)
    def failed(why, msg, *detail, keep=True, n=None):
        if why and (r2 := retry_fresh(why)) is not no_fresh: return r2
        BOX_FAILS[task["id"]] = n if n is not None else BOX_FAILS.get(task["id"], 0) + 1
        _run.note(lane, task["id"], msg, *detail)
        if keep: keep_box_log(log)
        return None
    def quota_return(qline=None, state="quota", logname=None):
        if qline: hold_lane_for_quota(qline)
        _run.save_wip(lane, task, tree, "quota, continue")
        return state, _run.receipt(task, tree, lane, state), logname or log.name
    def tier_fallback():
        if nt := _run.tier_next(tier_plans, tier_i, _run.tool_errors(box_text, lane, model)):
            for k in ("quota_line", "hold", "lane_hold"): task.pop(k, None)
            task["_tier"] = nt; task["_tier_resume"] = True; _run.note(lane, task["id"], "tier 429, falling back", tier_plans[nt]["model"])
            return offload(lane, task, tree, brief, limit)
        return no_fb
    reports = done_reports_named(brief, read_only_job(task["id"])); shown = box_brief(brief, reports) + box_land_note(task["id"])
    try:
        stall = _run.sandbox_a37.REVIEW_STALL_S if task["id"].startswith(("rv", "sec-", "hunt-")) else _run.sandbox_a37.STALL_S
        job_env = pools.pool_env_attempt(L, ta)
        run = _run.sandbox_a37.opencode_cmd(model, shown, stall=stall, variant=variant, config=job_env["OPENCODE_CONFIG_CONTENT"], **({"keyed": True} if keyed else {}))
        if keyed: env = job_env
        contract = {k: task["opts"][k] for k in ("output", "check", "review", "worktree", "branch", "privacy") if task.get("opts", {}).get(k)}
        if why == "ssh slot free" or task.get("ssh_only"): contract["ssh_only"] = True
        t2 = dict(task, opts={"where": "sandbox", "run": run, **({"env": env} if env else {"box_key": True}), **contract}, keep=True)
        t2["model_eff"], t2["variant_eff"] = model, variant; t2["box_files"] = reports
        if keep_tier: t2["_tier_resume"] = True
        if att: t2["_attach"] = att
        head = _run.git(tree[1], "rev-parse", "HEAD"); t_box = att["t0"] if att else time.time()
        try:
            r = sandbox_once(lane, t2, tree, log, fresh, timeout=limit, only=["agent37"], branches=_run.box_branches(brief, tree[1], strict=_run.base(task["id"]).startswith("rv")))
        finally:
            box_text = _run.log_text(log)
            if not pools.STOPPING[0]: BOXED.pop(task["id"], None)
        if _run.cancel_requested(task["id"]): return "cancelled", "-", log.name
        if r[0] == "stopped": return r
        _run.note(lane, task["id"], "offloaded to ssh" if box_text.startswith("sandbox ssh ") else "offloaded to agent37", why)
        spent = r[0] == "fail rc=124" and (bool(att and att.get("dead")) or time.time() - t_box >= limit)   # the whole time limit is gone
        if (r[0] in ("ok", "quota") or spent) and t2.get("box_id"): task["box_id"] = t2["box_id"]
        if r[0] != "ok":
            if r[0] == "quota" or (qline := box_quota_line()):
                if (fb := tier_fallback()) is not no_fb: return fb
                if r[0] == "quota":
                    for k in ("quota_line", "hold", "lane_hold"): task.update({k: t2[k]} if k in t2 else {})
                    qline, state, logname = task.get("quota_line") or "", r[0], r[2]
                else: state, logname = "quota", None
                return quota_return(qline, state, logname)
            if spent:   # ends like a host timeout, never the same hour again on a fresh box
                _run.save_wip(lane, task, tree, "timed out, continue", 124)
                return r[0], _run.receipt(task, tree, lane, r[0]), r[2]
            return failed("offload failed, fresh box retry", "offload failed, needs host", r[0], t2.get("tail", ""))
        if _run.base(task["id"]).startswith("rv") and _run.review_unreadable(box_text, task["id"].startswith("rvb-")):
            _run.reset_tree(tree[1], head)
            return failed("offload review could not read diff, fresh box retry", "offload review could not read diff, needs host", r[0], keep=False)
        blocked, line = ("", "") if _run.base(task["id"]).startswith(("rv", "split-")) or t2.get("box_refs") else _run.blocked_report(box_text, tree, head)
        if blocked:
            BOX_FAILS[task["id"]] = 2
            _run.note(lane, task["id"], "offload blocked, needs host", r[0], line[:200])
            if blocked == "part": BOX_LEFT[task["id"]] = line[:500]; return None
            _run.reset_tree(tree[1], head)
            (_run.OUT / f"{task['id']}.patch").unlink(missing_ok=True); return None
        if t2.get("box_refs"): task["box_refs"], task["box_moves"] = t2["box_refs"], t2["box_moves"]
        changed = _run.git(tree[1], "rev-parse", "HEAD") != head or bool(t2.get("box_refs"))
        final = _run.land_ready.final_message(box_text) if not changed else ""
        verdict = _run.land_ready.review_outcome(final)[0] if re.match(r"(?i)^\W*VERDICT\b", final) else None
        answered = not changed and (bool(verdict) or _run.rulings_done(task, log.name) or _run.routing.no_change_answer(box_text) or _run.report_noop(log.name, rf"(?i)\b({_run.NO_CHANGE})\b") and not _run.report_noop(log.name, rf"(?i)\b({_run.NOT_FOUND}|BLOCKED|NO HOST DATA)\b"))
        if answered: task["reported_nochange"] = True; task.update({"review_verdict": verdict} if verdict else {})
        if not changed and not _run.base(task["id"]).startswith(("rv", "split-", "ulrv-")) and not _run.noop_expected(_run.base(task["id"])) and not _run.routing.report_only(_run.base_all(task["id"]), task.get("brief", "")) and not answered:
            return failed("offload gave no work, fresh box retry", "offload gave no work, needs host", r[0], n=2)
        return (r[0], _run.receipt(task, tree, lane, r[0]), r[2]) if r[1] == "kept" else r
    except SshBusy as e:
        if _run.cancel_requested(task["id"]): return "cancelled", "-", log.name
        if pools.STOPPING[0]: return "stopped", "-", log.name
        _run.note(lane, task["id"], "box slot gone, runs on host", str(e)[:120])
        task.pop("host_reason", None); return host("other: no box slot")
    except Exception as e:
        if _run.cancel_requested(task["id"]): return "cancelled", "-", log.name
        if pools.STOPPING[0]: return "stopped", "-", log.name
        try: msg = _run.scrub(str(e)).replace(_run.api_key(), "***")[:100]
        except Exception: msg = _run.scrub(str(e))[:100]
        if qline := box_quota_line():
            if (fb := tier_fallback()) is not no_fb: return fb
            return quota_return(qline)
        if "instance_limit_reached" in str(e) or re.search(r"HTTP 409\b", str(e)):
            pools.paused["agent37"] = max(pools.paused.get("agent37", 0), time.time() + 300); _run.note("-", "-", "agent37 box pool held 5 min", "HTTP 409 instance_limit_reached"); return "held", "-", log.name
        if "did not reach the box" in msg or "done report unreadable" in msg:
            _run.note(lane, task["id"], "offload kept the reports on the host", msg); return None
        return failed(None, "offload failed, needs host", msg)
def hamster_failure_reason(rc, text):
    if rc == 0: return None
    tail = text[-3000:]
    if code := next((c for c in ("model_call_unavailable", "model_reply_empty") if re.search(r'"code"\s*:\s*"' + c + '"', tail)), None): return code
    if m := re.search(r"^hamster: HTTP ([1-5][0-9]{2})\b", tail, re.M): return "http_" + m[1]
    if "hamster: refused: balance is empty" in tail: return "credit_floor"
    if rc == 124: return "timeout"
    if re.search(r"^hamster: ask .* ended input_required:", tail, re.M): return "input_required"
    return "unclassified"
def spend_pace_month(text=None, now=None):
    """Projected Agent37 USD/month from the latest observed daily spend in provider_cos."""
    if text is None:
        try: text = (pathlib.Path(agent37.HERE) / "provider_costs.tsv").read_text(errors="replace")
        except OSError: return None
    latest = {}
    for line in text.splitlines():
        p = line.split("\t")
        if len(p) >= 4 and p[1] == "agent37": latest[p[2]] = p[3]
    try:
        days = float(latest.get("days_observed_7d") or 0)
        if days > 0 and latest.get("spend_7d_usd") is not None: return float(latest["spend_7d_usd"]) / max(1.0, min(7.0, days)) * 30.0
        if latest.get("spend_30d_usd") is not None: return float(latest["spend_30d_usd"])
        if latest.get("spend_today_usd") is not None: return float(latest["spend_today_usd"]) * 30.0
    except (TypeError, ValueError): pass
    return None
def care_checks(root=None, now=None):
    """Zero-token care checks: alert the coordinator once a day on spend pace > $50/month o."""
    root = pathlib.Path(root or agent37.HERE); now = time.time() if now is None else now
    path = root / ".a37_care.json"
    try: st = json.loads(path.read_text())
    except (OSError, ValueError): st = {}
    if not isinstance(st, dict): st = {}
    sent, day = [], time.strftime("%Y-%m-%d", time.gmtime(now))
    try: pace = spend_pace_month((root / "provider_costs.tsv").read_text(errors="replace"))
    except OSError: pace = None
    limit = float(agent37.cfg("spend_month_usd"))
    if pace is not None and pace > limit and st.get("spend_pace_day") != day:
        line = f"agent37 spend pace ${pace:.2f}/month is over ${limit:g}/month target"
        if agent37.alert(line): sent.append(line); st["spend_pace_day"] = day   # an undelivered line is retried on the next check
    yesterday = time.strftime("%Y-%m-%d", time.gmtime(now - 86400))
    start = now - (now % 86400) - 86400
    try:
        rows = []
        for row in history.rows(history.status_file(root))[-20000:]:
            c = list(row.cells)
            if len(c) < 4: continue
            ep, _md, c = history.row_stamp(c)
            if ep is not None and start <= ep <= start + 86460: rows.append(c)
    except Exception: rows = []
    if rows and st.get("low_use_day") != yesterday:
        ids = {c[2] if len(c) > 2 else "-" for c in rows
               if (c[3] if len(c) > 3 else "") == "offloaded to agent37" or (len(c) > 4 and c[3] == "sandbox" and c[4] == "agent37")}
        low = int(agent37.cfg("low_use_jobs"))
        if len(ids) < low:
            line = f"agent37 low use {yesterday}: {len(ids)} box job(s) (< {low}); boxes stay available"
            if agent37.alert(line): sent.append(line); st["low_use_day"] = yesterday
    if sent:
        try: path.write_text(json.dumps(st))
        except OSError: pass
    return sent
def a37_api(path):
    r = urllib.request.Request("https://api.agent37.com/v1/" + path, headers={"Authorization": "Bearer " + agent37.key()})
    return json.load(urllib.request.urlopen(r, timeout=20))
def a37_watch(root=None):
    """The hourly zero-token timer (`swarm a37-watch`): log balance, boxes and job counts, then run the care checks."""
    root = pathlib.Path(root or agent37.HERE)
    bal = a37_api("billing")["balance_usd"]; time.sleep(1.5); inst = a37_api("instances")["data"]
    rows = [r.raw.split("\t") for r in history.rows(history.status_file(root)) if "agent37" in r.raw][-400:]
    def rc(r): return next((c for c in r[3:] if c.startswith("rc=")), "")
    ok = sum(1 for r in rows if rc(r) == "rc=0"); bad = sum(1 for r in rows if (rc(r) and rc(r) != "rc=0") or "failed" in "".join(r[3:5]))
    load = os.getloadavg()[0]
    line = f"{time.strftime('%FT%TZ', time.gmtime())} bal={bal:.4f} boxes={len(inst)} a37_ok={ok} a37_bad={bad} load={load:.1f}"
    (root / "AGENT37_WATCH.log").open("a").write(line + "\n")
    (root / ".a37_bal").write_text(str(bal))
    sent = care_checks(root)   # one line to the coordinator only for spend pace > $50/mo or a low-use day; never a halt
    if bal <= 0.10:   # kept from the earlier watch
        if agent37.alert("agent37 balance low | " + line): sent = [*sent, "balance low"]
    print(line, sent)
def a37_sweeper():
    next_care = 0.0
    while True:
        try:
            agent37._pool_purge(); now = time.time(); gone = agent37.sweep_due(max(v["time_limit_s"] for v in pools.R["lanes"].values()) + 600, now)
            if gone: _run.note("-", "-", "agent37 orphans deleted", " ".join(gone))
            if now >= next_care: care_checks(_run.ROOT, now); next_care = now + 3600
        except Exception as e: _run.note("-", "-", "agent37 sweep failed", str(e)[:100])
        time.sleep(30)

HOST_FAULT = re.compile(r"no space left|disk full|enospc|quota exceeded on disk", re.I)
JOB_SLICE = "swarmjobs.slice"   # every host job's scope lives here, under one CPU ceiling

def disk_low():
    p = _run.WORK if _run.WORK.exists() else _run.ROOT
    try: u = shutil.disk_usage(str(p))
    except OSError: return False
    try: floor = float((pools.R.get("tidy") or {}).get("min_free_pct", (pools.R.get("limits") or {}).get("disk_min_free_pct", 15)))
    except (TypeError, ValueError): floor = 15.0
    return bool(u.total) and 100.0 * u.free / u.total < floor

def host_fault(state, log):
    if not state: return False
    if state.startswith("held"): return True
    if not state.startswith("fail"): return False
    try: tail = (_run.OUT / log).read_text(errors="replace")[-4000:]
    except OSError: tail = ""
    return bool(HOST_FAULT.search(f"{state} {tail}")) and disk_low()

def mem_avail():
    try: return int(re.search(r"MemAvailable:\s+(\d+)", open("/proc/meminfo").read()).group(1))
    except (OSError, AttributeError, ValueError): return None

def mem_cap_kb(mem):
    m = re.fullmatch(r"(\d+)([kKmMgG]?)", str(mem or "").strip())
    if not m: return None
    return int(m[1]) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[m[2].lower()] // 1024

def host_mem_ok(mem):
    cap, avail = mem_cap_kb(mem), mem_avail()
    if cap is None or avail is None: return True
    return avail >= cap + _run.MEM_RESERVE_KB

def host_hold(lane):
    return host_busy() and not (lane == "haiku" and _run.stuck_s() > 30 and mem_avail() >= 4_000_000) and not devin_floor(lane)

def devin_floor(lane, own=0):
    if (pools.R["lanes"].get(lane) or {}).get("tool") != "devin": return False
    running = sum(n for k, n in pools.active.items() if (pools.R["lanes"].get(k) or {}).get("tool") == "devin")
    return running - own < pools.R["tick"].get("devin_floor", 3) and mem_avail() >= 4_000_000

def load_limits():
    cores = os.cpu_count() or 1
    return float(_run.S.get("load_stop", cores)), float(_run.S.get("load_resume", cores * 0.75))

def host_jobs_max():
    return int(_run.S.get("host_jobs", max(1, (os.cpu_count() or 1) // 2)))

def host_full():
    return len(HOST) >= host_jobs_max()
